"""覆盖率门槛（A3）：解析、判定与 verifier 接线。

关键语义：门槛能红才算门槛。默认 0 = 关闭；开启后覆盖率低于门槛，
这一轮 TDD 判为失败并回注原因，而不是"记录一下继续走"。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from specflow.agents.verifier import Verifier, _source_roots
from specflow.quality import coverage_plugin_available, evaluate, parse_total

SAMPLE = """\
---------- coverage: platform win32, python 3.14 ----------
Name                  Stmts   Miss  Cover
-----------------------------------------
src/pkg/m.py             20      2    90%
src/pkg/util.py          10      5    50%
-----------------------------------------
TOTAL                    30      7    77%
"""


def test_parse_total() -> None:
    assert parse_total(SAMPLE) == 77.0
    assert parse_total("no coverage here") is None


def test_disabled_by_default() -> None:
    verdict = evaluate(SAMPLE, 0)
    assert verdict.status == "disabled"
    assert verdict.passed is True


def test_pass_and_fail() -> None:
    assert evaluate(SAMPLE, 75).status == "passed"
    failed = evaluate(SAMPLE, 80)
    assert failed.status == "failed"
    assert failed.passed is False
    assert "77%" in failed.detail and "80%" in failed.detail


def test_missing_total_is_unsupported_not_fake_pass() -> None:
    verdict = evaluate("1 passed in 0.01s", 80)
    assert verdict.status == "unsupported"
    assert verdict.total is None


def test_source_roots_skips_tests() -> None:
    assert _source_roots(["src/pkg/m.py", "src/pkg/util.py", "tests/test_m.py"]) == ["src"]
    assert _source_roots(["tests/test_m.py"]) == []
    assert _source_roots(["top_level.py"]) == []


def test_verifier_skips_coverage_for_non_python_stack(tmp_path: Path) -> None:
    (tmp_path / "go.mod").write_text("module demo\n", encoding="utf-8")
    from specflow.agents.base import AgentContext

    ctx = AgentContext(
        project_dir=tmp_path,
        task={"id": "T1", "files": ["main.go"]},
        tasks=[],
        design_brief="",
        domain_rules="",
        repo_brief="",
    )
    verifier = Verifier(coverage_min=80)
    args, note = verifier._coverage_args(ctx, verifier.detect(tmp_path))
    assert args == []
    assert "仅支持 python" in note


def test_verifier_reports_unsupported_without_plugin(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("specflow.agents.verifier.coverage_plugin_available", lambda: False)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    from specflow.agents.base import AgentContext

    ctx = AgentContext(
        project_dir=tmp_path,
        task={"id": "T1", "files": ["src/pkg/m.py"]},
        tasks=[],
        design_brief="",
        domain_rules="",
        repo_brief="",
    )
    verifier = Verifier(coverage_min=80)
    args, note = verifier._coverage_args(ctx, verifier.detect(tmp_path))
    assert args == []
    assert "pytest-cov" in note


@pytest.mark.skipif(not coverage_plugin_available(), reason="需要 pytest-cov")
def test_verifier_builds_cov_args_when_enabled(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    from specflow.agents.base import AgentContext

    ctx = AgentContext(
        project_dir=tmp_path,
        task={"id": "T1", "files": ["src/pkg/m.py"]},
        tasks=[],
        design_brief="",
        domain_rules="",
        repo_brief="",
    )
    verifier = Verifier(coverage_min=80)
    args, note = verifier._coverage_args(ctx, verifier.detect(tmp_path))
    assert note == ""
    assert "--cov=src" in args
