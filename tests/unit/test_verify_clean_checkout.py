"""干净副本验证脚本的契约：只含跟踪文件、不带本机产物、不继承宿主拦截开关。"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_script():
    path = REPO_ROOT / "scripts" / "verify_clean_checkout.py"
    spec = importlib.util.spec_from_file_location("verify_clean_checkout", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def script():
    return _load_script()


def test_tracked_files_are_relative_and_exist(script) -> None:
    names = script.tracked_files(REPO_ROOT)
    if not names:
        pytest.skip("不在 git 工作区内（用本脚本导出的纯净副本跑就会这样）")
    assert "pyproject.toml" in names
    assert all(not name.startswith(".git/") for name in names)
    assert all(not name.startswith(".venv/") for name in names)


def test_untracked_artifacts_never_enter_the_copy(script, tmp_path: Path) -> None:
    """本机残留产物（.pytest-tmp/ 等）绝不能被复制——那正是"本地绿、CI 红"的根源。"""
    marker = REPO_ROOT / ".pytest-tmp" / "clean-checkout-probe.txt"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("probe", encoding="utf-8")
    try:
        names = script.tracked_files(REPO_ROOT)
        assert ".pytest-tmp/clean-checkout-probe.txt" not in names
    finally:
        marker.unlink(missing_ok=True)


def test_copy_worktree_skips_missing_and_copies_content(script, tmp_path: Path) -> None:
    dest = tmp_path / "copy"
    dest.mkdir()
    copied = script.copy_worktree(REPO_ROOT, dest, ["pyproject.toml", "不存在的文件.txt"])
    assert copied == 1
    assert (dest / "pyproject.toml").read_text(encoding="utf-8") == (REPO_ROOT / "pyproject.toml").read_text(
        encoding="utf-8"
    )


def test_clean_env_strips_host_delete_guards(script, monkeypatch, tmp_path) -> None:
    """宿主的删除拦截开关不能带进副本，否则副本行为与本机不同、结论不可比。"""
    monkeypatch.setenv("CODEBUDDY_SAFE_DELETE_ENABLED", "0")
    monkeypatch.setenv("CODEBUDDY_SAFE_DELETE_BULK_STATE_DIR", "x")
    monkeypatch.setenv("CODEBUDDY_TOOL_CALL_ID", "y")
    monkeypatch.setenv("SPECFLOW_KEEP_ME", "1")
    env = script._clean_env(tmp_path)
    assert "CODEBUDDY_SAFE_DELETE_ENABLED" not in env
    assert "CODEBUDDY_SAFE_DELETE_BULK_STATE_DIR" not in env
    assert "CODEBUDDY_TOOL_CALL_ID" not in env
    assert env.get("SPECFLOW_KEEP_ME") == "1"
    assert os.environ.get("CODEBUDDY_TOOL_CALL_ID") == "y"


def test_clean_env_pins_writable_temp_inside_copy(script, tmp_path) -> None:
    """TMPDIR/TEMP/TMP 必须钉到副本内：宿主 temp 不可写时 pytest 建临时文件会直接崩。

    钉死之后副本不再继承宿主环境，也就不会把 `mkdtemp()` 落到仓库根目录
    （旧版就是这么在根目录堆出几十个随机名空目录的）。
    """
    env = script._clean_env(tmp_path)
    expected = str(tmp_path / ".tmp-temp")
    for key in ("TMPDIR", "TEMP", "TMP"):
        assert env.get(key) == expected, key
    assert (tmp_path / ".tmp-temp").is_dir()
