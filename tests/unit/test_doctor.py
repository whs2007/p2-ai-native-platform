"""`specflow doctor`：环境自检报告的分支覆盖（docs/07 §5.10）。

约定：不修改 specflow 源码；live 分支只检查配置推导，不发起任何网络请求。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from specflow.config import Settings
from specflow.doctor import CheckItem, _check_writable, _parse_version, run_doctor


def make_settings(tmp_path: Path, **overrides: str) -> Settings:
    base = {"LLM_MODE": "mock", "PLATFORM_MODE": "mock"}
    base.update(overrides)
    return Settings.load(project_dir=tmp_path, overrides=base)


def check_map(result: dict) -> dict[str, dict]:
    return {item["name"]: item for item in result["checks"]}


# ---------------------------------------------------------------------- #
# 主路径：全新空项目 → 全 PASS（允许 WARN 提示项）
# ---------------------------------------------------------------------- #
def test_run_doctor_passes_on_fresh_project(tmp_path: Path) -> None:
    result = run_doctor(make_settings(tmp_path))
    checks = check_map(result)
    assert result["ok"] is True
    assert "环境自检通过" in result["rendered"]
    # Python / 版本 / skills / mock 数据 / 可写性均应 PASS
    assert checks["python"]["status"] == "PASS"
    assert checks["specflow"]["status"] == "PASS"
    assert checks["llm_mode"]["status"] == "PASS" and "mock" in checks["llm_mode"]["detail"]
    assert checks["skills"]["status"] == "PASS"
    assert checks["platform_mock_data"]["status"] == "PASS"
    assert checks["writable"]["status"] == "PASS"
    assert checks["pytest"]["status"] in {"PASS", "WARN"}
    # 未初始化的项目只 WARN，不算失败
    assert checks["spec_init"]["status"] == "WARN"
    assert checks["hooks_json"]["status"] == "WARN"
    assert checks["agents_md"]["status"] == "WARN"


# ---------------------------------------------------------------------- #
# 错误分支：LLM_MODE=live 但缺 key
# ---------------------------------------------------------------------- #
def test_run_doctor_fails_when_llm_live_without_key(tmp_path: Path) -> None:
    # 平台根目录 .env 可能带 LLM_API_KEY，这里显式置空隔离
    result = run_doctor(make_settings(tmp_path, LLM_MODE="live", LLM_API_KEY=""))
    checks = check_map(result)
    assert result["ok"] is False
    assert checks["llm_mode"]["status"] == "FAIL"
    assert checks["llm_key"]["status"] == "FAIL"
    assert "LLM_API_KEY" in checks["llm_key"]["detail"]
    assert "存在 FAIL" in result["rendered"]


# ---------------------------------------------------------------------- #
# 错误分支：state.json 不可解析（目录占位）→ spec_init FAIL
# ---------------------------------------------------------------------- #
def test_run_doctor_fails_when_spec_state_unreadable(tmp_path: Path) -> None:
    (tmp_path / ".spec" / "state.json").mkdir(parents=True)
    result = run_doctor(make_settings(tmp_path))
    checks = check_map(result)
    assert result["ok"] is False
    assert checks["spec_init"]["status"] == "FAIL"
    assert "无法解析" in checks["spec_init"]["detail"]
    assert "init --force" in checks["spec_init"]["detail"]


# ---------------------------------------------------------------------- #
# local 平台：identity.json 决定 local_identity PASS / FAIL
# ---------------------------------------------------------------------- #
def test_run_doctor_local_platform_checks_identity(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, PLATFORM_MODE="local")
    result = run_doctor(settings)
    checks = check_map(result)
    assert checks["platform_mode"]["status"] == "PASS"
    assert checks["local_identity"]["status"] == "FAIL"
    assert result["ok"] is False

    identity = settings.spec_dir / "platform" / "identity.json"
    identity.parent.mkdir(parents=True, exist_ok=True)
    identity.write_text("{}", encoding="utf-8")
    result = run_doctor(settings)
    assert check_map(result)["local_identity"]["status"] == "PASS"
    assert result["ok"] is True


# ---------------------------------------------------------------------- #
# helper：CheckItem.render / _parse_version / _check_writable
# ---------------------------------------------------------------------- #
def test_check_item_render() -> None:
    item = CheckItem("python", "PASS", "3.14.2（要求 >=3.11）")
    assert item.render() == "[PASS] python: 3.14.2（要求 >=3.11）"


def test_parse_version_variants() -> None:
    assert _parse_version("# AGENTS.md\n版本：v2.3\n") == "v2.3"
    assert _parse_version("") == "（版本未知）"
    assert _parse_version("没有任何版本标记") == "（版本未知）"


def test_check_writable_passes_then_reports_unwritable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _check_writable(tmp_path) is True

    def boom(self: Path, text: str, **kwargs: object) -> int:
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_text", boom)
    assert _check_writable(tmp_path) is False
