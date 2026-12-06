"""patch 式编辑（A3）：unified diff 应用器 + Executor 的 content/patch 二选一。

关注点不是"补丁能打上"，而是"打不上时必须失败"——错位的补丁比没打补丁危险。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from specflow.agents import AgentContext, Executor
from specflow.agents.base import AgentResult
from specflow.errors import GateBlocked
from specflow.patch import PatchError, apply_unified_diff, count_hunks

ORIGINAL = "def add(a, b):\n    return a - b\n\n\ndef sub(a, b):\n    return a - b\n"
# 空上下文行必须带一个空格前缀（unified diff 语法），用列表构造避免 W293
DIFF = "\n".join(
    [
        "--- a/m.py",
        "+++ b/m.py",
        "@@ -1,6 +1,7 @@",
        " def add(a, b):",
        "-    return a - b",
        "+    return a + b",
        " ",
        " ",
        " def sub(a, b):",
        "+    # 保持减法语义",
        "     return a - b",
    ]
)


# ---------------------------------------------------------------------- #
# diff 应用器
# ---------------------------------------------------------------------- #
def test_apply_replaces_and_inserts() -> None:
    result = apply_unified_diff(ORIGINAL, DIFF)
    assert "return a + b" in result.text
    assert "# 保持减法语义" in result.text
    assert result.added == 2
    assert result.removed == 1


def test_apply_multi_hunk() -> None:
    original = "a\nb\nc\nd\ne\nf\n"
    diff = "@@ -2,2 +2,2 @@\n b\n-c\n+C\n@@ -5,2 +5,2 @@\n e\n-f\n+F\n"
    assert apply_unified_diff(original, diff).text == "a\nb\nC\nd\ne\nF\n"


def test_apply_preserves_crlf() -> None:
    original = "a\r\nb\r\n"
    diff = "@@ -1,2 +1,2 @@\n a\n-b\n+B\n"
    assert apply_unified_diff(original, diff).text == "a\r\nB\r\n"


def test_apply_keeps_untouched_tail() -> None:
    original = "one\ntwo\nthree\nfour\n"
    diff = "@@ -1,2 +1,2 @@\n one\n-two\n+TWO\n"
    assert apply_unified_diff(original, diff).text == "one\nTWO\nthree\nfour\n"


def test_context_mismatch_raises_with_position() -> None:
    with pytest.raises(PatchError) as excinfo:
        apply_unified_diff(ORIGINAL, DIFF.replace("def sub(a, b):", "def subtract(a, b):"))
    assert "上下文不匹配" in str(excinfo.value)
    assert "第 5 行" in str(excinfo.value)


def test_empty_or_headerless_patch_raises() -> None:
    with pytest.raises(PatchError):
        apply_unified_diff(ORIGINAL, "   ")
    with pytest.raises(PatchError) as excinfo:
        apply_unified_diff(ORIGINAL, "--- a/m.py\n+++ b/m.py\n")
    assert "没有 hunk" in str(excinfo.value)


def test_hunk_count_mismatch_raises() -> None:
    bad = "@@ -1,99 +1,99 @@\n def add(a, b):\n"
    with pytest.raises(PatchError) as excinfo:
        apply_unified_diff(ORIGINAL, bad)
    assert "hunk 行数不符" in str(excinfo.value)


def test_count_hunks() -> None:
    assert count_hunks(DIFF) == 1
    assert count_hunks("@@ -1 +1 @@\n-a\n+b\n@@ -3 +3 @@\n-c\n+d\n") == 2


# ---------------------------------------------------------------------- #
# Executor
# ---------------------------------------------------------------------- #
def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "src" / "pkg" / "m.py").write_text(ORIGINAL, encoding="utf-8")
    return repo


def _ctx(repo: Path) -> AgentContext:
    task = {
        "id": "T1",
        "files": ["src/pkg/m.py"],
        "test_first": True,
        "acceptance": ["a"],
    }
    return AgentContext(
        project_dir=repo,
        task=task,
        tasks=[task],
        design_brief="方案",
        domain_rules="规则",
        repo_brief="仓库",
    )


def _result(files: list[dict]) -> AgentResult:
    return AgentResult(data={"files": files}, usage={}, model="stub")


def test_executor_applies_patch_in_place(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    ctx = _ctx(repo)
    written = Executor(None).write(ctx, _result([{"path": "src/pkg/m.py", "patch": DIFF}]))
    assert written == [repo / "src" / "pkg" / "m.py"]
    text = (repo / "src" / "pkg" / "m.py").read_text(encoding="utf-8")
    assert "return a + b" in text
    assert "def sub(a, b):" in text  # 未触碰的部分原样保留


def test_executor_rejects_patch_on_missing_file(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    ctx = _ctx(repo)
    ctx.task["files"] = ["src/pkg/m.py", "src/pkg/new.py"]  # 先过 C-01 范围检查
    with pytest.raises(GateBlocked) as excinfo:
        Executor(None).write(ctx, _result([{"path": "src/pkg/new.py", "patch": DIFF}]))
    assert "补丁目标不存在" in str(excinfo.value.message)


def test_executor_rejects_content_and_patch_together(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    ctx = _ctx(repo)
    with pytest.raises(GateBlocked) as excinfo:
        Executor(None).write(ctx, _result([{"path": "src/pkg/m.py", "content": "x\n", "patch": DIFF}]))
    assert "只能二选一" in str(excinfo.value.message)


def test_executor_rejects_bad_patch_with_reason(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    ctx = _ctx(repo)
    with pytest.raises(GateBlocked) as excinfo:
        Executor(None).write(
            ctx,
            _result([{"path": "src/pkg/m.py", "patch": DIFF.replace("def sub", "def subtract")}]),
        )
    message = str(excinfo.value.message)
    assert "补丁无法应用" in message and "上下文不匹配" in message
    # 失败时不得改动原文件
    assert (repo / "src" / "pkg" / "m.py").read_text(encoding="utf-8") == ORIGINAL


def test_executor_still_supports_content(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    ctx = _ctx(repo)
    Executor(None).write(ctx, _result([{"path": "src/pkg/m.py", "content": "print(1)\n"}]))
    assert (repo / "src" / "pkg" / "m.py").read_text(encoding="utf-8") == "print(1)\n"
