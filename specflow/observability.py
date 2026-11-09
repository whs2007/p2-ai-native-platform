"""可观测性内核：指标注册表 + 结构化事件流 + Prometheus 文本暴露（零依赖）。

三层职责
--------
1. **指标（metrics）**：`Counter` / `Gauge` / `Histogram`，进程内聚合。
   供 `specflow metrics`（Prometheus 文本格式）与 Web `/metrics` 抓取。
2. **事件（events）**：每次阶段执行落一条 JSONL，供 SLO / 错误预算跨进程计算。
   （进程重启后 Counter 归零，时序分析必须走事件流，这点在 ADR-016 里写明。）
3. **结构化日志（logs）**：排障用，带 `trace_id` 串联一次命令内的多次 span。

设计取舍
--------
- **不引入 prometheus_client**：项目硬约束是零运行时依赖（ADR-001），部署形态是
  单机 CLI + 本地 Web。这里实现 Prometheus 文本协议的**最小子集**，采集端可直读，
  但不做 push / remote-write / exemplar。
- **label 基数上限**：每个指标最多 `MAX_SERIES` 条时间序列，超出部分丢弃并计数。
  这是生产里最常见的自伤（把 user_id 当 label 打爆内存），宁可在内核层拦住。
- **写盘失败不抛**：可观测性是旁路，不能因为磁盘满让主流程失败；失败计数进
  `specflow_telemetry_dropped_total`。
"""

from __future__ import annotations

import contextvars
import json
import threading
import time
import uuid
from bisect import bisect_left
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

__all__ = [
    "DEFAULT_BUCKETS",
    "MAX_SERIES",
    "Counter",
    "Gauge",
    "Histogram",
    "MetricsRegistry",
    "TraceSpan",
    "current_trace_id",
    "events_dir",
    "get_registry",
    "iter_stage_events",
    "log_event",
    "logs_dir",
    "new_trace_id",
    "record_stage_event",
    "render_event_metrics",
    "render_prometheus",
    "reset_registry",
    "stage_events_path",
]

#: 每个指标允许的最大时间序列数（label 组合数），防基数爆炸
MAX_SERIES = 200

#: Histogram 默认桶（秒）：覆盖 LLM 调用、CI 执行、锁等待三类量级
DEFAULT_BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
    60.0,
    90.0,
    150.0,
    300.0,
)

_LABEL_KEY = tuple[str, ...]


def _now_iso() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="milliseconds")


def _labels_key(labelnames: _LABEL_KEY, labels: Mapping[str, str]) -> tuple[str, ...]:
    unknown = set(labels) - set(labelnames)
    if unknown:
        raise ValueError(f"未声明的 label：{'、'.join(sorted(unknown))}（可用：{', '.join(labelnames)}）")
    return tuple(str(labels.get(name, "")) for name in labelnames)


def _fmt_labels(labelnames: Sequence[str], values: Sequence[str]) -> str:
    if not labelnames:
        return ""
    pairs = ",".join(f'{name}="{_escape(value)}"' for name, value in zip(labelnames, values, strict=True))
    return "{" + pairs + "}"


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


# --------------------------------------------------------------------------- #
# 指标类型
# --------------------------------------------------------------------------- #
class _Metric:
    """指标基类：持有名字、帮助文本、label 维度与线程锁。"""

    kind = "untyped"

    def __init__(self, name: str, help_text: str = "", labelnames: Iterable[str] = ()) -> None:
        if not name.replace("_", "").replace(":", "").isalnum():
            raise ValueError(f"非法指标名：{name!r}（只允许字母、数字、下划线）")
        self.name = name
        self.help = help_text
        self.labelnames: _LABEL_KEY = tuple(labelnames)
        self._lock = threading.Lock()
        self.dropped = 0

    # 子类实现
    def _render_series(self) -> list[tuple[tuple[str, ...], str, float]]:
        raise NotImplementedError

    def _render_extra(self) -> list[str]:
        return []

    def render(self) -> list[str]:
        with self._lock:
            series = self._render_series()
            extra = self._render_extra()
        lines = [f"# HELP {self.name} {self.help}", f"# TYPE {self.name} {self.kind}"]
        for values, suffix, value in series:
            lines.append(f"{self.name}{suffix or _fmt_labels(self.labelnames, values)} {value}")
        lines.extend(extra)
        return lines

    def _guard(self, count: int) -> bool:
        """基数守卫：超过 MAX_SERIES 就丢弃并计数（调用方需持锁）。"""
        if count > MAX_SERIES:
            self.dropped += 1
            return False
        return True

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            series = self._render_series()
        return {
            "name": self.name,
            "type": self.kind,
            "help": self.help,
            "labelnames": list(self.labelnames),
            "dropped": self.dropped,
            "series": [
                {"labels": dict(zip(self.labelnames, values, strict=True)), "value": value}
                for values, _, value in series
            ],
        }


class Counter(_Metric):
    """单调递增计数器。`inc()` 只接受非负增量。"""

    kind = "counter"

    def __init__(self, name: str, help_text: str = "", labelnames: Iterable[str] = ()) -> None:
        super().__init__(name, help_text, labelnames)
        self._values: dict[tuple[str, ...], float] = {}

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        if amount < 0:
            raise ValueError("Counter 不能减少；需要可增可减请用 Gauge")
        key = _labels_key(self.labelnames, labels)
        with self._lock:
            if key not in self._values and not self._guard(len(self._values) + 1):
                return
            self._values[key] = self._values.get(key, 0.0) + float(amount)

    def value(self, **labels: str) -> float:
        key = _labels_key(self.labelnames, labels)
        with self._lock:
            return self._values.get(key, 0.0)

    def total(self) -> float:
        with self._lock:
            return float(sum(self._values.values()))

    def _render_series(self) -> list[tuple[tuple[str, ...], str, float]]:
        return [(key, "", value) for key, value in sorted(self._values.items())]

    def snapshot(self) -> dict[str, Any]:
        data = super().snapshot()
        data["total"] = self.total()
        return data


class Gauge(_Metric):
    """瞬时值：可 set / inc / dec。（例：待批准门数、打开中的熔断数）"""

    kind = "gauge"

    def __init__(self, name: str, help_text: str = "", labelnames: Iterable[str] = ()) -> None:
        super().__init__(name, help_text, labelnames)
        self._values: dict[tuple[str, ...], float] = {}

    def set(self, value: float, **labels: str) -> None:
        key = _labels_key(self.labelnames, labels)
        with self._lock:
            if key not in self._values and not self._guard(len(self._values) + 1):
                return
            self._values[key] = float(value)

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        key = _labels_key(self.labelnames, labels)
        with self._lock:
            if key not in self._values and not self._guard(len(self._values) + 1):
                return
            self._values[key] = self._values.get(key, 0.0) + float(amount)

    def dec(self, amount: float = 1.0, **labels: str) -> None:
        self.inc(-amount, **labels)

    def value(self, **labels: str) -> float:
        key = _labels_key(self.labelnames, labels)
        with self._lock:
            return self._values.get(key, 0.0)

    def _render_series(self) -> list[tuple[tuple[str, ...], str, float]]:
        return [(key, "", value) for key, value in sorted(self._values.items())]


@dataclass
class _HistogramSeries:
    counts: list[int]
    total: float = 0.0
    count: int = 0


class Histogram(_Metric):
    """累积直方图：输出 `_bucket`（含 `+Inf`）、`_sum`、`_count`。"""

    kind = "histogram"

    def __init__(
        self,
        name: str,
        help_text: str = "",
        labelnames: Iterable[str] = (),
        buckets: Sequence[float] = DEFAULT_BUCKETS,
    ) -> None:
        super().__init__(name, help_text, labelnames)
        self.buckets = tuple(sorted(float(b) for b in buckets))
        self._values: dict[tuple[str, ...], _HistogramSeries] = {}

    def observe(self, value: float, **labels: str) -> None:
        key = _labels_key(self.labelnames, labels)
        with self._lock:
            series = self._values.get(key)
            if series is None:
                if not self._guard(len(self._values) + 1):
                    return
                series = _HistogramSeries(counts=[0] * (len(self.buckets) + 1))
                self._values[key] = series
            index = bisect_left(self.buckets, float(value))
            series.counts[index] += 1
            series.total += float(value)
            series.count += 1

    def count(self, **labels: str) -> int:
        key = _labels_key(self.labelnames, labels)
        with self._lock:
            series = self._values.get(key)
            return series.count if series else 0

    def quantile(self, q: float, **labels: str) -> float | None:
        """按桶插值估算分位数（桶粒度，非精确值）。"""
        key = _labels_key(self.labelnames, labels)
        with self._lock:
            series = self._values.get(key)
            if series is None or series.count == 0:
                return None
            target = q * series.count
            cumulative = 0
            for index, hits in enumerate(series.counts):
                cumulative += hits
                if cumulative >= target:
                    upper = self.buckets[index] if index < len(self.buckets) else float("inf")
                    return upper
            return float("inf")

    def _render_series(self) -> list[tuple[tuple[str, ...], str, float]]:
        # 直方图的输出形态（_bucket/_sum/_count）与基类的一维 series 不兼容，
        # 因此 render() 与 snapshot() 都被本类覆盖；此方法仅为满足基类契约。
        return []

    def render(self) -> list[str]:
        with self._lock:
            items = sorted(self._values.items())
            dropped = self.dropped
        lines = [f"# HELP {self.name} {self.help}", f"# TYPE {self.name} histogram"]
        for key, series in items:
            cumulative = 0
            for index, hits in enumerate(series.counts):
                cumulative += hits
                bound = self.buckets[index] if index < len(self.buckets) else float("inf")
                labels = dict(zip(self.labelnames, key, strict=True))
                labels["le"] = _bound_text(bound)
                lines.append(
                    f"{self.name}_bucket{_fmt_labels(list(labels), list(labels.values()))} {cumulative}"
                )
            labels = dict(zip(self.labelnames, key, strict=True))
            base = _fmt_labels(self.labelnames, key)
            lines.append(f"{self.name}_sum{base} {series.total}")
            lines.append(f"{self.name}_count{base} {series.count}")
        if dropped:
            lines.append(f"# {self.name} dropped_series {dropped}")
        return lines

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            items = sorted(self._values.items())
            dropped = self.dropped
        return {
            "name": self.name,
            "type": self.kind,
            "help": self.help,
            "labelnames": list(self.labelnames),
            "dropped": dropped,
            "series": [
                {
                    "labels": dict(zip(self.labelnames, key, strict=True)),
                    "count": series.count,
                    "sum": series.total,
                    "buckets": {
                        _bound_text(bound): sum(series.counts[: index + 1])
                        for index, bound in enumerate((*self.buckets, float("inf")))
                    },
                }
                for key, series in items
            ],
        }


def _bound_text(bound: float) -> str:
    return "+Inf" if bound == float("inf") else _num(bound)


def _num(value: float) -> str:
    """数字格式化：整数不带小数点，其余保留最短可逆表示。"""
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    return repr(round(value, 9))


# --------------------------------------------------------------------------- #
# 注册表
# --------------------------------------------------------------------------- #
class MetricsRegistry:
    """线程安全的指标注册表：同名同类型返回同一实例，类型冲突直接报错。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._metrics: dict[str, _Metric] = {}

    def counter(self, name: str, help_text: str = "", labelnames: Iterable[str] = ()) -> Counter:
        return self._get(name, Counter, help_text, tuple(labelnames))

    def gauge(self, name: str, help_text: str = "", labelnames: Iterable[str] = ()) -> Gauge:
        return self._get(name, Gauge, help_text, tuple(labelnames))

    def histogram(
        self,
        name: str,
        help_text: str = "",
        labelnames: Iterable[str] = (),
        buckets: Sequence[float] = DEFAULT_BUCKETS,
    ) -> Histogram:
        metric = self._get(name, Histogram, help_text, tuple(labelnames))
        return metric

    def _get(self, name: str, cls: type[Any], help_text: str, labelnames: _LABEL_KEY) -> Any:
        with self._lock:
            existing = self._metrics.get(name)
            if existing is not None:
                if not isinstance(existing, cls):
                    raise TypeError(
                        f"指标 {name} 已注册为 {type(existing).__name__}，不能当 {cls.__name__} 用"
                    )
                if existing.labelnames != labelnames:
                    raise ValueError(
                        f"指标 {name} 的 label 维度不一致：已注册 {existing.labelnames}，本次 {labelnames}"
                    )
                return existing
            metric = cls(name, help_text, labelnames)
            self._metrics[name] = metric
            return metric

    def metrics(self) -> list[_Metric]:
        with self._lock:
            return [self._metrics[name] for name in sorted(self._metrics)]

    def snapshot(self) -> list[dict[str, Any]]:
        return [metric.snapshot() for metric in self.metrics()]

    def render(self) -> str:
        lines: list[str] = []
        for metric in self.metrics():
            lines.extend(metric.render())
        return "\n".join(lines) + ("\n" if lines else "")

    def reset(self) -> None:
        with self._lock:
            self._metrics.clear()


_DEFAULT_REGISTRY = MetricsRegistry()


def get_registry() -> MetricsRegistry:
    """进程级默认注册表。"""
    return _DEFAULT_REGISTRY


def reset_registry() -> None:
    """清空默认注册表（仅测试使用）。"""
    _DEFAULT_REGISTRY.reset()


def render_prometheus(registry: MetricsRegistry | None = None) -> str:
    return (registry or get_registry()).render()


def render_event_metrics(settings: Any, *, window_days: int = 7) -> str:
    """从阶段事件文件聚合出 Prometheus 文本（跨进程口径）。

    进程内注册表只反映当前进程；Web 控制台、CI 这类场景需要的是「最近的运行情况」，
    那只能从 `.spec/metrics/stage-events-*.jsonl` 汇总。这里只导出两个最有用的事件指标：
    阶段执行次数（按 stage/result）与耗时总和/次数（可算平均耗时）。
    """
    counts: dict[tuple[str, str], int] = {}
    duration_sum: dict[str, float] = {}
    duration_count: dict[str, int] = {}
    for event in iter_stage_events(settings, limit_days=window_days):
        stage = str(event.get("stage") or "unknown")
        result = str(event.get("result") or "unknown")
        counts[(stage, result)] = counts.get((stage, result), 0) + 1
        try:
            seconds = float(event.get("duration_ms") or 0.0) / 1000.0
        except (TypeError, ValueError):
            seconds = 0.0
        duration_sum[stage] = duration_sum.get(stage, 0.0) + seconds
        duration_count[stage] = duration_count.get(stage, 0) + 1

    lines: list[str] = [
        "# HELP specflow_stage_runs_total 阶段执行次数（来自事件流，跨进程）",
        "# TYPE specflow_stage_runs_total counter",
    ]
    for (stage, result), value in sorted(counts.items()):
        lines.append(f'specflow_stage_runs_total{{stage="{stage}",result="{result}"}} {value}')

    lines += [
        "# HELP specflow_stage_duration_seconds 阶段累计耗时（秒）",
        "# TYPE specflow_stage_duration_seconds summary",
    ]
    for stage in sorted(duration_sum):
        lines.append(f'specflow_stage_duration_seconds_sum{{stage="{stage}"}} {duration_sum[stage]:.6f}')
        lines.append(f'specflow_stage_duration_seconds_count{{stage="{stage}"}} {duration_count[stage]}')
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# trace 上下文
# --------------------------------------------------------------------------- #
_TRACE_ID: contextvars.ContextVar[str] = contextvars.ContextVar("specflow_trace_id", default="")
_SPAN_ID: contextvars.ContextVar[str] = contextvars.ContextVar("specflow_span_id", default="")


def new_trace_id() -> str:
    """生成 16 位十六进制 trace id（非密码学用途，仅串联日志）。"""
    return uuid.uuid4().hex[:16]


def current_trace_id() -> str:
    return _TRACE_ID.get()


@dataclass
class TraceSpan:
    """同步上下文管理器：设置 span 并记录耗时。"""

    name: str
    attributes: dict[str, Any] = field(default_factory=dict)
    _token: contextvars.Token[str] | None = None
    _start: float = 0.0

    def __enter__(self) -> TraceSpan:
        if not _TRACE_ID.get():
            _TRACE_ID.set(new_trace_id())
        self._token = _SPAN_ID.set(self.name)
        self._start = time.perf_counter()
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: Any) -> None:
        _ = (exc_type, exc, tb)
        if self._token is not None:
            _SPAN_ID.reset(self._token)
        self.attributes.setdefault("duration_ms", round((time.perf_counter() - self._start) * 1000, 3))


# --------------------------------------------------------------------------- #
# 落盘：事件流与结构化日志
# --------------------------------------------------------------------------- #
def _spec_dir(settings: Any) -> Path:
    spec_dir = getattr(settings, "spec_dir", None)
    if spec_dir is None:
        raise AttributeError("settings 缺少 spec_dir，无法定位可观测性目录")
    return Path(spec_dir)


def events_dir(settings: Any) -> Path:
    return _spec_dir(settings) / "metrics"


def logs_dir(settings: Any) -> Path:
    return _spec_dir(settings) / "logs"


def stage_events_path(settings: Any, *, stamp: str | None = None) -> Path:
    day = stamp or datetime.now().strftime("%Y%m%d")
    return events_dir(settings) / f"stage-events-{day}.jsonl"


def _append_jsonl(path: Path, payload: Mapping[str, Any]) -> bool:
    """追加一行 JSON；任何 IO 失败都吞掉并返回 False（旁路不阻断主流程）。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        with open(path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(line)
        return True
    except OSError:
        try:
            get_registry().counter("specflow_telemetry_dropped_total", "可观测性写入失败次数", ("sink",)).inc(
                sink="file"
            )
        except Exception:  # pragma: no cover - 兜底：绝不让观测影响主流程
            pass
        return False


def log_event(event: str, *, level: str = "info", settings: Any = None, **fields: Any) -> bool:
    """结构化日志：一行一条 JSON，带 trace_id 便于串联一次命令的多个 span。"""
    payload: dict[str, Any] = {
        "ts": _now_iso(),
        "level": level,
        "event": event,
    }
    trace_id = current_trace_id()
    if trace_id:
        payload["trace_id"] = trace_id
    span_id = _SPAN_ID.get()
    if span_id:
        payload["span"] = span_id
    payload.update({key: value for key, value in fields.items() if value is not None})
    if settings is None:
        return False
    return _append_jsonl(logs_dir(settings) / "specflow.jsonl", payload)


def record_stage_event(
    settings: Any,
    *,
    stage: str,
    command: str,
    result: str,
    duration_ms: float,
    exit_code: int = 0,
    gate_failures: int = 0,
    rounds: int = 1,
    error: str | None = None,
    **extra: Any,
) -> bool:
    """记录一次阶段执行（SLO 的数据源）。`result` ∈ ok/failed/blocked/needs_human。"""
    payload: dict[str, Any] = {
        "ts": _now_iso(),
        "stage": stage,
        "command": command,
        "result": result,
        "duration_ms": round(float(duration_ms), 3),
        "exit_code": int(exit_code),
        "gate_failures": int(gate_failures),
        "rounds": int(rounds),
        "trace_id": current_trace_id() or None,
    }
    if error:
        payload["error"] = error
    payload.update(extra)
    return _append_jsonl(stage_events_path(settings), payload)


def iter_stage_events(settings: Any, *, limit_days: int = 7) -> Iterator[dict[str, Any]]:
    """按时间正序读取最近 N 天的事件（损坏行跳过，不中断）。"""
    directory = events_dir(settings)
    if not directory.is_dir():
        return
    files = sorted(directory.glob("stage-events-*.jsonl"))[-max(1, limit_days) :]
    for path in files:
        try:
            with open(path, encoding="utf-8") as handle:
                for raw in handle:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        yield json.loads(raw)
                    except json.JSONDecodeError:
                        continue
        except OSError:
            continue


def append_event_file(settings: Any, name: str, payload: Mapping[str, Any]) -> bool:
    """把任意事件写进 metrics 目录（供 DR / 诊断使用）。"""
    return _append_jsonl(events_dir(settings) / name, payload)
