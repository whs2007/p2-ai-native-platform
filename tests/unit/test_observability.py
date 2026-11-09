"""可观测性内核：指标语义、Prometheus 暴露、事件流与旁路安全。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from specflow.config import Settings
from specflow.observability import (
    MAX_SERIES,
    Counter,
    Gauge,
    Histogram,
    MetricsRegistry,
    TraceSpan,
    current_trace_id,
    events_dir,
    iter_stage_events,
    log_event,
    record_stage_event,
    render_prometheus,
    reset_registry,
)


def make_settings(tmp_path: Path) -> Settings:
    return Settings.load(
        project_dir=tmp_path,
        overrides={"LLM_MODE": "mock", "PLATFORM_MODE": "mock", "SPECFLOW_OWNER": "tester"},
    )


# ---------------------------------------------------------------------- #
# 指标语义
# ---------------------------------------------------------------------- #
def test_counter_accumulates_per_label_set() -> None:
    counter = Counter("demo_total", "次数", ("result",))
    counter.inc(result="ok")
    counter.inc(2, result="ok")
    counter.inc(result="fail")

    assert counter.value(result="ok") == 3
    assert counter.value(result="fail") == 1
    assert counter.total() == 4


def test_counter_rejects_negative_and_unknown_label() -> None:
    counter = Counter("demo_total", "", ("result",))
    with pytest.raises(ValueError, match="不能减少"):
        counter.inc(-1, result="ok")
    with pytest.raises(ValueError, match="未声明的 label"):
        counter.inc(bogus="x")


def test_label_cardinality_is_capped() -> None:
    """label 爆炸必须在内核层拦住，而不是把内存打满。"""
    counter = Counter("demo_total", "", ("task",))
    for index in range(MAX_SERIES + 5):
        counter.inc(task=f"t{index}")

    assert len(counter.snapshot()["series"]) == MAX_SERIES
    assert counter.dropped == 5


def test_gauge_set_inc_dec() -> None:
    gauge = Gauge("demo_gauge", "", ("queue",))
    gauge.set(5, queue="gate")
    gauge.inc(queue="gate")
    gauge.dec(2, queue="gate")
    assert gauge.value(queue="gate") == 4


def test_histogram_buckets_are_cumulative() -> None:
    hist = Histogram("demo_seconds", "", ("stage",), buckets=(0.1, 1.0, 10.0))
    for value in (0.05, 0.5, 5.0):
        hist.observe(value, stage="S3")

    text = hist.render()
    assert "# TYPE demo_seconds histogram" in text
    # 0.05 落在 <=0.1 桶；0.5 落在 <=1.0；5.0 落在 <=10.0 → 累积 1/2/3
    assert 'demo_seconds_bucket{stage="S3",le="0.1"} 1' in text
    assert 'demo_seconds_bucket{stage="S3",le="1"} 2' in text
    assert 'demo_seconds_bucket{stage="S3",le="10"} 3' in text
    assert 'demo_seconds_bucket{stage="S3",le="+Inf"} 3' in text
    assert 'demo_seconds_count{stage="S3"} 3' in text


def test_histogram_quantile_uses_bucket_upper_bound() -> None:
    hist = Histogram("demo_seconds", "", buckets=(0.1, 1.0, 10.0))
    assert hist.quantile(0.5) is None

    for value in (0.05, 0.5, 5.0, 9.0):
        hist.observe(value)
    # 4 个样本，p50 目标 2，落在 <=1.0 桶
    assert hist.quantile(0.5) == 1.0
    assert hist.quantile(0.99) == 10.0


def test_registry_rejects_type_and_label_conflicts() -> None:
    registry = MetricsRegistry()
    registry.counter("demo_total", "", ("a",))

    with pytest.raises(TypeError, match="不能当 Gauge 用"):
        registry.gauge("demo_total")
    with pytest.raises(ValueError, match="label 维度不一致"):
        registry.counter("demo_total", "", ("a", "b"))


def test_registry_returns_same_instance() -> None:
    registry = MetricsRegistry()
    first = registry.counter("demo_total")
    second = registry.counter("demo_total")
    assert first is second


def test_prometheus_text_has_help_type_and_values() -> None:
    registry = MetricsRegistry()
    registry.counter("specflow_stage_total", "阶段执行次数", ("result",)).inc(3, result="ok")
    registry.gauge("specflow_gate_pending", "待批准门数").set(2)

    text = registry.render()

    assert "# HELP specflow_stage_total 阶段执行次数" in text
    assert "# TYPE specflow_stage_total counter" in text
    assert 'specflow_stage_total{result="ok"} 3' in text
    assert "specflow_gate_pending 2" in text
    assert render_prometheus(registry) == text


def test_label_values_are_escaped() -> None:
    registry = MetricsRegistry()
    registry.counter("demo_total", "", ("note",)).inc(note='say "hi"\\bye')
    assert r'note="say \"hi\"\\bye"' in registry.render()


# ---------------------------------------------------------------------- #
# 事件流与结构化日志
# ---------------------------------------------------------------------- #
def test_stage_event_is_written_and_read_back(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)

    assert (
        record_stage_event(
            settings,
            stage="S3",
            command="/tech-design",
            result="ok",
            duration_ms=1234.5,
            rounds=2,
        )
        is True
    )

    events = list(iter_stage_events(settings))
    assert len(events) == 1
    event = events[0]
    assert event["stage"] == "S3"
    assert event["result"] == "ok"
    assert event["duration_ms"] == 1234.5
    assert event["rounds"] == 2
    assert event["ts"]


def test_iter_stage_events_skips_corrupted_lines(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    record_stage_event(settings, stage="S1", command="/explore", result="ok", duration_ms=1.0)
    path = next(events_dir(settings).glob("stage-events-*.jsonl"))
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("{这不是合法 JSON\n")
    record_stage_event(settings, stage="S2", command="/tech-design", result="failed", duration_ms=2.0)

    stages = [event["stage"] for event in iter_stage_events(settings)]
    assert stages == ["S1", "S2"]


def test_log_event_contains_trace_id(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)

    with TraceSpan("stage-run") as span:
        span.attributes["stage"] = "S3"
        log_event("stage.start", settings=settings, stage="S3")

    line = (settings.spec_dir / "logs" / "specflow.jsonl").read_text(encoding="utf-8").strip()
    payload = json.loads(line)
    assert payload["event"] == "stage.start"
    assert payload["trace_id"] == current_trace_id()
    assert payload["span"] == "stage-run"
    assert span.attributes["duration_ms"] >= 0


def test_telemetry_write_failure_never_raises(tmp_path: Path) -> None:
    """旁路不能把主流程带崩：目录被文件占位时只记 dropped，不抛异常。"""
    settings = make_settings(tmp_path)
    settings.spec_dir.mkdir(parents=True, exist_ok=True)
    for name in ("metrics", "logs"):
        (settings.spec_dir / name).write_text("占位", encoding="utf-8")

    assert record_stage_event(settings, stage="S1", command="/x", result="ok", duration_ms=1.0) is False
    assert log_event("boom", settings=settings) is False


def test_reset_registry_clears_default(tmp_path: Path) -> None:
    from specflow.observability import get_registry

    get_registry().counter("demo_total").inc()
    reset_registry()
    assert get_registry().metrics() == []
