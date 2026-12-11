"""E3 跨产物一致性分析单测：输入缺失 / 五条规则 / 变异验证。

v2 新增：M1–M3 输入缺失（旧实现会假绿）、C4 order 覆盖、C5 孤儿报告、严重级。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from scripts.analyze import analyze_repo
from specflow.artifacts.store import ArtifactStore
from specflow.config import Settings

ROOT = Path(__file__).resolve().parents[2]

DESIGN = {"changes": [{"path": "src/a.py"}, {"path": "tests/test_a.py"}]}
TASKS = {"tasks": [{"id": "T1", "files": ["src/a.py", "tests/test_a.py"]}], "order": ["T1"]}
TDD = {"tasks": [{"id": "T1"}]}


def _write_appendix(repo: Path, name: str, sections: list[str], appendix: dict) -> None:
    """构造带附录的产物：附录是正文末尾 `## 附录：结构化数据` 的 json fence。"""
    from specflow.artifacts.frontmatter import render

    meta = {"id": f"ART-{name.upper()}-0001", "name": name, "stage": "test", "version": 1, "status": "draft"}
    body = "\n".join(f"## {s}\n\n内容" for s in sections)
    body += "\n\n## 附录：结构化数据\n\n```json\n" + json.dumps(appendix, ensure_ascii=False, sort_keys=True) + "\n```\n"
    path = repo / ".spec" / "artifacts" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(meta, body), encoding="utf-8")


def _write_all(repo: Path, *, design: dict | None = DESIGN, tasks: dict | None = TASKS, tdd: dict | None = TDD) -> None:
    if design is not None:
        _write_appendix(repo, "design.md", ["选型对比", "模块改动"], design)
    if tasks is not None:
        _write_appendix(repo, "tasks.md", ["任务表", "依赖顺序"], tasks)
    if tdd is not None:
        _write_appendix(repo, "tdd-report.md", ["执行摘要"], tdd)


def test_all_rules_pass_on_consistent_artifacts(tmp_path: Path) -> None:
    _write_all(tmp_path)
    report = analyze_repo(tmp_path)
    assert report["ok"], report["findings"]
    assert report["inputs"]["design_changes"] == 2
    assert report["summary"] == {"errors": 0, "warnings": 0}


def test_c1_detects_design_path_missing_in_tasks(tmp_path: Path) -> None:
    _write_all(tmp_path, design={"changes": [{"path": "src/orphan.py"}]}, tasks={"tasks": [], "order": []})
    report = analyze_repo(tmp_path)
    assert any(f["rule"] == "C1" and "src/orphan.py" in f["detail"] for f in report["findings"])
    assert not report["ok"]


def test_c2_detects_task_without_test_file(tmp_path: Path) -> None:
    _write_all(tmp_path, tasks={"tasks": [{"id": "T1", "files": ["src/a.py"]}], "order": ["T1"]})
    report = analyze_repo(tmp_path)
    assert any(f["rule"] == "C2" and "T1" in f["detail"] for f in report["findings"])


def test_c3_detects_task_without_tdd_coverage(tmp_path: Path) -> None:
    _write_all(
        tmp_path,
        tasks={"tasks": [{"id": "T9", "files": ["src/a.py", "tests/test_a.py"]}], "order": ["T9"]},
        tdd={"tasks": [{"id": "T1"}]},
    )
    report = analyze_repo(tmp_path)
    assert any(f["rule"] == "C3" and "T9" in f["detail"] for f in report["findings"])


def test_c4_detects_order_missing_task(tmp_path: Path) -> None:
    _write_all(
        tmp_path,
        tasks={
            "tasks": [
                {"id": "T1", "files": ["src/a.py", "tests/test_a.py"]},
                {"id": "T2", "files": ["src/b.py", "tests/test_b.py"]},
            ],
            "order": ["T1"],
        },
        tdd={"tasks": [{"id": "T1"}, {"id": "T2"}]},
    )
    report = analyze_repo(tmp_path)
    assert any(f["rule"] == "C4" and "T2" in f["detail"] for f in report["findings"])


def test_c5_orphan_tdd_task_is_warning_not_error(tmp_path: Path) -> None:
    _write_all(tmp_path, tdd={"tasks": [{"id": "T1"}, {"id": "T2"}]})
    report = analyze_repo(tmp_path)
    assert report["ok"]  # warning 不阻断
    assert report["summary"]["warnings"] == 1
    assert any(f["rule"] == "C5" and f["severity"] == "warning" for f in report["findings"])


def test_missing_artifact_is_never_green(tmp_path: Path) -> None:
    _write_all(tmp_path, tasks=None)
    report = analyze_repo(tmp_path)
    assert not report["ok"]
    assert "tasks.md" in report["inputs"]["missing"]
    assert any(f["rule"] == "M2" and "tasks.md" in f["detail"] for f in report["findings"])


def test_non_repo_returns_error(tmp_path: Path) -> None:
    report = analyze_repo(tmp_path)
    assert report["error"] == "not_a_specflow_repo"
    assert not report["ok"]


def test_real_demo_artifacts_are_consistent() -> None:
    repo = ROOT / ".demo" / "visit-import"
    if not (repo / ".spec" / "artifacts" / "tasks.md").is_file():
        return  # demo 未跑过则跳过（不依赖顺序）
    report = analyze_repo(repo)
    assert report["ok"], report["findings"]
