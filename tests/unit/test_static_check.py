"""静态质量门禁：AST 语法 + 危险调用检测。"""

from __future__ import annotations

from specflow.agents.static_check import check_implementation


def _write(repo, name: str, text: str):
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_clean_implementation_has_no_issues(tmp_path) -> None:
    path = _write(tmp_path, "src/mod.py", "def add(a, b):\n    return a + b\n")
    assert check_implementation(tmp_path, [path]) == []


def test_syntax_error_is_reported(tmp_path) -> None:
    path = _write(tmp_path, "src/broken.py", "def f(:\n    pass\n")
    issues = check_implementation(tmp_path, [path])
    assert len(issues) == 1
    assert "语法解析失败" in issues[0]["error"]


def test_dynamic_execution_is_reported(tmp_path) -> None:
    path = _write(tmp_path, "src/dynamic.py", "payload = '1+1'\nvalue = eval(payload)\n")
    issues = check_implementation(tmp_path, [path])
    assert any("eval" in item["error"] for item in issues)


def test_shell_true_is_reported(tmp_path) -> None:
    path = _write(
        tmp_path,
        "src/runner.py",
        "import subprocess\nsubprocess.run('ls', shell=True)\n",
    )
    issues = check_implementation(tmp_path, [path])
    assert any("shell=True" in item["error"] for item in issues)


def test_missing_files_are_skipped(tmp_path) -> None:
    assert check_implementation(tmp_path, [tmp_path / "nope.py", tmp_path / "notes.md"]) == []


def test_relative_paths_are_resolved_and_deduplicated(tmp_path) -> None:
    path = _write(tmp_path, "src/mod.py", "value = exec('1')\n")
    issues = check_implementation(tmp_path, ["src/mod.py", path, "src/mod.py"])
    assert len(issues) == 1
