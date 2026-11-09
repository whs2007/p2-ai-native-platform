"""SLO 与错误预算：口径正确性（分母、样本不足、预算燃尽）与输出。"""

from __future__ import annotations

import json
from pathlib import Path

from specflow.config import Settings
from specflow.observability import record_stage_event
from specflow.slo import MIN_SAMPLES, SLODefinition, SLOReport, SLOStatus, evaluate


def make_settings(tmp_path: Path) -> Settings:
    return Settings.load(
        project_dir=tmp_path,
        overrides={"LLM_MODE": "mock", "PLATFORM_MODE": "mock", "SPECFLOW_OWNER": "tester"},
    )


def seed(settings: Settings, *, ok: int = 0, failed: int = 0, blocked: int = 0, needs_human: int = 0) -> None:
    for _ in range(ok):
        record_stage_event(settings, stage="S3", command="/tech-design", result="ok", duration_ms=100.0)
    for _ in range(failed):
        record_stage_event(settings, stage="S3", command="/tech-design", result="failed", duration_ms=50.0)
    for _ in range(blocked):
        record_stage_event(settings, stage="S4", command="/plan-task", result="blocked", duration_ms=5.0)
    for _ in range(needs_human):
        record_stage_event(settings, stage="S5", command="/add", result="needs_human", duration_ms=900.0)


AVAILABILITY_ONLY = [
    SLODefinition(
        name="stage_availability",
        title="阶段可用性",
        objective=0.9,
        kind="availability",
    )
]


def test_availability_excludes_policy_outcomes(tmp_path: Path) -> None:
    """门控阻断与需人工介入不算系统失败，否则「门控越严 SLO 越差」。"""
    settings = make_settings(tmp_path)
    seed(settings, ok=9, failed=1, blocked=20, needs_human=10)

    report = evaluate(settings, slos=AVAILABILITY_ONLY)
    status = report.statuses[0]

    assert status.samples == 10
    assert status.actual == 0.9
    assert status.met is True
    assert "blocked" in status.note


def test_all_denominator_counts_every_execution(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    seed(settings, ok=9, failed=1, blocked=10)
    slo = [
        SLODefinition(
            name="throughput_success",
            title="全执行成功率",
            objective=0.9,
            kind="availability",
            denominator="all",
        )
    ]

    status = evaluate(settings, slos=slo).statuses[0]
    assert status.samples == 20
    assert status.actual == 0.45
    assert status.met is False


def test_small_sample_is_not_judged(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    seed(settings, ok=MIN_SAMPLES - 1)

    status = evaluate(settings, slos=AVAILABILITY_ONLY).statuses[0]
    assert status.met is None
    assert status.actual == 1.0
    assert "样本不足" in status.note


def test_error_budget_and_burn_rate(tmp_path: Path) -> None:
    """100 次执行、目标 0.9 → 预算 10 次失败；实际失败 5 → 燃尽 0.5。"""
    settings = make_settings(tmp_path)
    seed(settings, ok=95, failed=5)

    status = evaluate(settings, slos=AVAILABILITY_ONLY).statuses[0]
    assert status.budget_total == 10.0
    assert status.budget_consumed == 5.0
    assert status.burn_rate == 0.5


def test_burn_rate_over_one_means_over_budget(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    seed(settings, ok=10, failed=10)

    status = evaluate(settings, slos=AVAILABILITY_ONLY).statuses[0]
    assert status.met is False
    assert status.burn_rate == 5.0  # 预算 = 20×0.1 = 2，消耗 10 → 燃尽 5×


def test_latency_slo_uses_successful_runs_only(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    for _ in range(10):
        record_stage_event(settings, stage="S3", command="/x", result="ok", duration_ms=1000.0)
    # 失败执行再慢也不进延迟统计
    for _ in range(3):
        record_stage_event(settings, stage="S3", command="/x", result="failed", duration_ms=999_000.0)
    slo = [
        SLODefinition(
            name="stage_latency_p95",
            title="P95 ≤ 2s",
            objective=1.0,
            kind="latency",
            threshold_s=2.0,
        )
    ]

    status = evaluate(settings, slos=slo).statuses[0]
    assert status.samples == 10
    assert status.actual == 1.0
    assert status.met is True


def test_latency_slo_fails_when_p95_exceeds(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    for duration in (100.0, 200.0, 300.0, 400.0, 500.0, 90_000.0):
        record_stage_event(settings, stage="S3", command="/x", result="ok", duration_ms=duration)
    slo = [
        SLODefinition(
            name="stage_latency_p95",
            title="P95 ≤ 60s",
            objective=1.0,
            kind="latency",
            threshold_s=60.0,
        )
    ]

    status = evaluate(settings, slos=slo).statuses[0]
    assert status.met is False


def test_convergence_slo_counts_rounds(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    for rounds in (1, 2, 3, 5, 6):
        record_stage_event(
            settings,
            stage="S5",
            command="/add",
            result="ok",
            duration_ms=100.0,
            rounds=rounds,
        )
    slo = [
        SLODefinition(
            name="tdd_convergence",
            title="3 轮内收敛",
            objective=0.8,
            kind="convergence",
            max_rounds=3,
        )
    ]

    status = evaluate(settings, slos=slo).statuses[0]
    assert status.samples == 5
    assert status.actual == 0.6
    assert status.met is False


def test_empty_window_reports_no_verdict(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    report = evaluate(settings)
    assert report.events == 0
    assert report.all_met is None
    assert "样本不足" in report.render()


def test_report_serialises_to_json(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    seed(settings, ok=10)
    report = evaluate(settings, slos=AVAILABILITY_ONLY)
    payload = json.loads(json.dumps(report.to_dict(), ensure_ascii=False))
    assert payload["events"] == 10
    assert payload["slos"][0]["name"] == "stage_availability"


def test_render_contains_verdict_word(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    seed(settings, ok=10)
    text = evaluate(settings, slos=AVAILABILITY_ONLY).render()
    assert "SLO 报告" in text
    assert "达标" in text


def test_status_and_report_defaults() -> None:
    status = SLOStatus(name="x", title="X", objective=1.0, kind="availability", window_days=1)
    assert status.actual is None and status.met is None
    report = SLOReport(window_days=1, events=0)
    assert report.all_met is None
