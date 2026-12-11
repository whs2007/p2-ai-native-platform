"""E2 需求澄清门禁单测：检测 / 章节标题 / 幂等保存 / 未答复门控 / CLI 退出码。

v2 新增：只认标题行、重跑保留答案且不升版本、unresolved()、--check 只读、--require-answered。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from specflow.artifacts.store import ArtifactStore
from specflow.clarify import analyze, detect, load_existing_answers, render, save_report, unresolved
from specflow.config import Settings


def test_detect_finds_enumerable_ambiguity() -> None:
    questions = detect("系统需要尽快响应，支持等多种场景，尽量做到用户友好。")
    assert questions
    assert any("尽快" in q.signal for q in questions)
    assert all(q.evidence.startswith("L1:") for q in questions)


def test_detect_is_deterministic_and_bounded() -> None:
    text = " ".join(["尽快、合理、美观、用户友好、等等"] * 20)
    a = detect(text)
    b = detect(text)
    assert [q.signal for q in a] == [q.signal for q in b]
    assert len(a) <= 5  # 5 问上限


def test_clean_spec_not_false_positive() -> None:
    report = analyze(
        "# PRD\n\n## 背景\nX\n\n## 需求条目\nREQ-01: ...\n\n## 验收标准\n精确阈值\n\n## 范围外\nY"
    )
    assert report.passed
    assert report.questions == ()
    assert "未检出" in render(report)


def test_analyze_flags_missing_sections() -> None:
    report = analyze("# PRD\n\n## 背景\n只有背景")
    assert not report.passed
    signals = {q.signal for q in report.questions}
    assert signals == {"缺章节:验收标准", "缺章节:范围外"}


def test_body_mention_does_not_count_as_section() -> None:
    # 旧实现用子串匹配：一句「暂无验收标准」就算写了该章节 → 假通过
    report = analyze("# PRD\n\n## 背景\n目前没有验收标准，也不讨论范围外。")
    signals = {q.signal for q in report.questions}
    assert "缺章节:验收标准" in signals
    assert "缺章节:范围外" in signals


def test_save_report_writes_artifact(settings: Settings) -> None:
    report = analyze("尽快完成，用户友好。")
    path = save_report(settings, report, answers={"Q-01": "P95 < 500ms"})
    assert path.is_file()
    text = path.read_text(encoding="utf-8")
    assert "需求澄清清单" in text
    assert "P95 < 500ms" in text
    assert ArtifactStore(settings).load("clarifications.md").meta["stage"] == "clarify"


def test_save_report_is_idempotent_and_preserves_answers(settings: Settings) -> None:
    report = analyze("尽快完成，用户友好。")
    save_report(settings, report, answers={"Q-01": "P95 < 500ms"})
    before = ArtifactStore(settings).load("clarifications.md")
    save_report(settings, report, answers={"Q-01": "P95 < 500ms"})
    after = ArtifactStore(settings).load("clarifications.md")
    assert after.version == before.version  # 内容未变 → 不升版本
    assert after.hash == before.hash
    assert load_existing_answers(settings)["Q-01"] == "P95 < 500ms"

    # 补一个新答案：旧答案不能被覆盖
    save_report(settings, report, answers={"Q-02": "并发 < 100"})
    answers = load_existing_answers(settings)
    assert answers["Q-01"] == "P95 < 500ms"
    assert answers["Q-02"] == "并发 < 100"


def test_unresolved_reports_pending_questions(settings: Settings) -> None:
    report = analyze("尽快完成，用户友好。")
    save_report(settings, report, answers={"Q-01": "P95 < 500ms"})
    pending = unresolved(settings)
    assert pending
    assert all(q.id != "Q-01" for q in pending)
    assert {q.id for q in pending} <= {q.id for q in report.questions}


def test_unresolved_empty_without_artifact(settings: Settings) -> None:
    assert unresolved(settings) == []


def _run_cli(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    from conftest import hook_env

    return subprocess.run(
        [sys.executable, "-m", "specflow", "clarify", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=hook_env(repo),  # 与项目 run_cli 同口径：临时仓库需显式注入 PYTHONPATH
    )


def _seed_prd(settings: Settings) -> None:
    ArtifactStore(settings).save(
        "prd.md",
        "# PRD\n\n## 背景\nX\n\n## 需求条目\nREQ-01: 尽快完成\n\n## 验收标准\nA\n\n## 范围外\nB",
        meta={"source": "file:docs/prd/prd.md"},
        stage="prd-input",
    )


def test_cli_strict_exit_code(inited_repo: Path, settings: Settings) -> None:
    _seed_prd(settings)

    strict = _run_cli(inited_repo, "--strict")
    assert strict.returncode == 2, strict.stdout + strict.stderr
    assert "尽快" in strict.stdout

    non_strict = _run_cli(inited_repo)
    assert non_strict.returncode == 0, non_strict.stderr


def test_cli_check_is_read_only(inited_repo: Path, settings: Settings) -> None:
    _seed_prd(settings)
    checked = _run_cli(inited_repo, "--check")
    assert checked.returncode == 0, checked.stderr
    assert not (settings.artifacts_dir / "clarifications.md").exists()
    assert "只读检查" in checked.stdout


def test_cli_require_answered_and_answer_file(inited_repo: Path, settings: Settings) -> None:
    _seed_prd(settings)
    pending = _run_cli(inited_repo, "--require-answered")
    assert pending.returncode == 2, pending.stdout + pending.stderr

    artifact = ArtifactStore(settings).load("clarifications.md")
    questions = (artifact.appendix() or {}).get("questions") or []
    answers = {item["id"]: f"回答 {item['id']}" for item in questions}
    answers_path = inited_repo / "answers.json"
    answers_path.write_text(json.dumps(answers, ensure_ascii=False), encoding="utf-8")

    resolved = _run_cli(inited_repo, "--require-answered", "--answers-file", str(answers_path))
    assert resolved.returncode == 0, resolved.stdout + resolved.stderr
    assert not unresolved(settings)


def test_cli_missing_prd_returns_needs_human(inited_repo: Path) -> None:
    result = _run_cli(inited_repo)
    assert result.returncode == 3  # ADR-010：需人工提供输入，不是「门控拒绝」
    assert "未找到 PRD" in result.stderr


def test_strict_gates_blocks_tech_design_until_answered(inited_repo: Path, settings: Settings) -> None:
    _seed_prd(settings)
    assert _run_cli(inited_repo).returncode == 0  # 默认只出报告，不阻断

    from conftest import hook_env

    env = {**hook_env(inited_repo), "SPECFLOW_STRICT_GATES": "1"}
    blocked = subprocess.run(
        [sys.executable, "-m", "specflow", "run", "/tech-design"],
        cwd=inited_repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    assert blocked.returncode == 2, blocked.stdout + blocked.stderr
    assert "未答复的澄清问题" in blocked.stdout + blocked.stderr
