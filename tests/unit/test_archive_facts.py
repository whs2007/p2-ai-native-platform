"""S7 归档的「变更清单」必须锚定实跑文件，不能是模型的想象。

live 实测暴露过：S4 拆出 4 个任务，演示按设计只跑 `/add --task T1`，而 S7 的
archive-record.md 却按「整特性」叙述——变更清单里写了 `importer.py`、
`tests/test_importer.py` 的完整实现，实际这两个文件根本没动过。归档是给人复查用的，
文案不可核对就等于没归档。修法：把 S5 实跑写入的文件当机器事实注入上下文，并在
§4 首行原样列出（`_actual_files` / `_changes_section`）。
"""

from __future__ import annotations

from pathlib import Path

from specflow.engine.runner import _actual_files, _changes_section


def test_actual_files_marks_missing_and_sorts(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    appendix = {
        "tasks": [
            {"task_id": "T1", "files": ["src/a.py", "tests/test_a.py"]},
            # 同一个文件被多个任务写过 → 只留一条
            {"task_id": "T2", "files": ["src/a.py"]},
        ]
    }

    assert _actual_files(appendix, tmp_path) == [
        {"path": "src/a.py", "exists": True},
        # 报告里有、盘上没有：如实标 False，不假装存在
        {"path": "tests/test_a.py", "exists": False},
    ]


def test_actual_files_tolerates_old_report_and_dirty_rows(tmp_path: Path) -> None:
    # 旧产物没有 files 字段：返回空列表，而不是拿 tasks.md 的文件范围去补
    assert _actual_files({"tasks": [{"task_id": "T1"}]}, tmp_path) == []
    assert _actual_files(None, tmp_path) == []
    assert _actual_files({"tasks": [{"files": [None, 3, ""]}]}, tmp_path) == []


def test_changes_section_leads_with_machine_facts() -> None:
    body = _changes_section([{"path": "src/a.py", "exists": True}], ["新增 a.py 的导入实现"])

    assert body.splitlines()[0] == "实跑写入：`src/a.py`"
    assert "- 新增 a.py 的导入实现" in body


def test_changes_section_marks_vanished_file() -> None:
    body = _changes_section([{"path": "src/a.py", "exists": False}], [])

    assert body.splitlines()[0] == "实跑写入：`src/a.py`（不存在）"
    assert "- （无说明）" in body


def test_changes_section_says_no_record_instead_of_guessing() -> None:
    body = _changes_section([], ["重写 importer.py"])

    head = body.splitlines()[0]
    assert head.startswith("实跑写入：（")
    assert "未记录文件" in head
    # 模型叙述照样保留，但排在事实行之后，读者不会把它当清单
    assert body.splitlines()[-1] == "- 重写 importer.py"
