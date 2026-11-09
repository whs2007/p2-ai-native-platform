"""SLO 与错误预算：把「流水线跑得好不好」变成可计算的对象（零依赖）。

口径（先写死再实现）
------------------------------
- **可用性分母只算「系统该成功的执行」**：`ok` 与 `failed`。
  `blocked`（门控拒绝）与 `needs_human`（需人工介入）是**策略性结果**，
  不是系统错误——把它们算进失败率会让「门控越严 SLO 越差」，激励方向反了。
- **SLO 不是门禁**：SLO 只观测与报警，不阻断阶段执行。阻断只由门控（gate）决定。
- **窗口内样本不足时明确标注**：少于 `MIN_SAMPLES` 条事件时 `met=None`（不判定），
  避免「1 次成功 = 100% 可用」这种自欺。
- **错误预算**：`预算总量 = 分母 × (1 - 目标)`，`已消耗 = 失败数`，
  燃尽率（burn rate）= 已消耗 / 预算总量，>1 表示窗口内已超支。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Literal

from specflow.observability import iter_stage_events

__all__ = [
    "DEFAULT_SLOS",
    "MIN_SAMPLES",
    "SLODefinition",
    "SLOReport",
    "SLOStatus",
    "evaluate",
    "render_report",
]

#: 少于该样本数时给出 `met=None`（不判定），避免小样本结论
MIN_SAMPLES = 5

SLOKind = Literal["availability", "latency", "convergence"]


@dataclass(frozen=True)
class SLODefinition:
    """一条 SLO 定义。

    - `kind="availability"`：成功率，`denominator` 决定哪些结果计入分母；
    - `kind="latency"`：P95 耗时，需 `threshold_s`；
    - `kind="convergence"`：TDD 收敛，`max_rounds` 内算达成。
    """

    name: str
    title: str
    objective: float
    kind: SLOKind
    window_days: int = 7
    threshold_s: float | None = None
    max_rounds: int = 3
    #: availability 的分母口径：system = 只算 ok/failed；all = 全部执行
    denominator: Literal["system", "all"] = "system"


DEFAULT_SLOS: tuple[SLODefinition, ...] = (
    SLODefinition(
        name="stage_availability",
        title="阶段执行可用性（ok / (ok+failed)）",
        objective=0.99,
        kind="availability",
    ),
    SLODefinition(
        name="stage_latency_p95",
        title="阶段 P95 耗时 ≤ 60s",
        objective=0.95,
        kind="latency",
        threshold_s=60.0,
    ),
    SLODefinition(
        name="tdd_convergence",
        title="TDD 在 3 轮内收敛",
        objective=0.90,
        kind="convergence",
        max_rounds=3,
    ),
)


@dataclass
class SLOStatus:
    """单条 SLO 的窗口内结论。"""

    name: str
    title: str
    objective: float
    kind: SLOKind
    window_days: int
    samples: int = 0
    numerator: float = 0.0
    denominator: float = 0.0
    actual: float | None = None
    met: bool | None = None
    budget_total: float | None = None
    budget_consumed: float | None = None
    burn_rate: float | None = None
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "objective": self.objective,
            "kind": self.kind,
            "window_days": self.window_days,
            "samples": self.samples,
            "numerator": self.numerator,
            "denominator": self.denominator,
            "actual": self.actual,
            "met": self.met,
            "budget_total": self.budget_total,
            "budget_consumed": self.budget_consumed,
            "burn_rate": self.burn_rate,
            "note": self.note,
        }


@dataclass
class SLOReport:
    window_days: int
    events: int
    statuses: list[SLOStatus] = field(default_factory=list)

    @property
    def all_met(self) -> bool | None:
        """全部达成返回 True；任一未达成返回 False；全无样本返回 None。"""
        judged = [status.met for status in self.statuses if status.met is not None]
        if not judged:
            return None
        return all(judged)

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_days": self.window_days,
            "events": self.events,
            "all_met": self.all_met,
            "slos": [status.to_dict() for status in self.statuses],
        }

    def render(self) -> str:
        lines = [f"SLO 报告（窗口 {self.window_days} 天，样本 {self.events} 条阶段事件）", ""]
        header = f"{'SLO':<22}{'目标':>8}{'实际':>10}{'达成':>8}{'燃尽率':>10}  样本"
        lines.append(header)
        lines.append("-" * len(header))
        for status in self.statuses:
            actual = "—" if status.actual is None else f"{status.actual:.4f}"
            met = "—" if status.met is None else ("达标" if status.met else "未达标")
            burn = "—" if status.burn_rate is None else f"{status.burn_rate:.2f}"
            lines.append(
                f"{status.name:<22}{status.objective:>8.4f}{actual:>10}{met:>8}{burn:>10}  {status.samples}"
            )
            if status.note:
                lines.append(f"  └ {status.note}")
        verdict = self.all_met
        pending = sum(1 for status in self.statuses if status.met is None)
        lines.append("")
        if verdict is None:
            lines.append("结论：样本不足，无法判定（先跑几次 `specflow run` 再回来看）。")
        elif verdict:
            suffix = f"（另有 {pending} 条因样本不足未判定）" if pending else ""
            lines.append(f"结论：已判定的 SLO 全部达标{suffix}。")
        else:
            lines.append("结论：存在未达标的 SLO，先看燃尽率最高的那条。")
        return "\n".join(lines)


def _quantile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    # 最近秩法（nearest-rank）：小样本下比线性插值更保守
    index = min(len(ordered) - 1, max(0, round(q * len(ordered) + 0.5) - 1))
    return ordered[index]


def evaluate(
    settings: Any,
    *,
    window_days: int = 7,
    slos: Iterable[SLODefinition] | None = None,
) -> SLOReport:
    """按窗口聚合事件流，计算 SLO 与错误预算。"""
    definitions = list(slos or DEFAULT_SLOS)
    events = [
        event
        for event in iter_stage_events(settings, limit_days=window_days)
        if str(event.get("result") or "") in {"ok", "failed", "blocked", "needs_human"}
    ]
    report = SLOReport(window_days=window_days, events=len(events))
    for definition in definitions:
        report.statuses.append(_evaluate_one(definition, events, window_days=window_days))
    return report


def _evaluate_one(
    definition: SLODefinition,
    events: list[dict[str, Any]],
    *,
    window_days: int,
) -> SLOStatus:
    status = SLOStatus(
        name=definition.name,
        title=definition.title,
        objective=definition.objective,
        kind=definition.kind,
        window_days=window_days,
    )

    if definition.kind == "availability":
        if definition.denominator == "all":
            pool = events
        else:
            pool = [e for e in events if e.get("result") in {"ok", "failed"}]
        ok = sum(1 for e in pool if e.get("result") == "ok")
        status.samples = len(pool)
        status.numerator = float(ok)
        status.denominator = float(len(pool))
        status.actual = (ok / len(pool)) if pool else None
        status.note = (
            "分母只含 ok/failed（blocked 与 needs_human 属策略性结果，不计入可用性）"
            if definition.denominator == "system"
            else "分母含全部执行"
        )

    elif definition.kind == "latency":
        threshold = float(definition.threshold_s or 60.0)
        durations = [float(e.get("duration_ms") or 0.0) / 1000.0 for e in events if e.get("result") == "ok"]
        p95 = _quantile(durations, 0.95)
        status.samples = len(durations)
        status.actual = p95
        status.note = f"只统计成功执行的耗时（失败耗时不代表正常路径）；P95 ≤ {threshold:g}s 视为达成" + (
            f"，当前 {p95:.2f}s" if p95 is not None else ""
        )
        if p95 is not None:
            status.numerator = 1.0 if p95 <= threshold else 0.0
            status.denominator = 1.0
        # 延迟型 SLO 用「达标窗口比例」表达：单窗口即 0/1
        status.met = None if len(durations) < MIN_SAMPLES else bool(p95 is not None and p95 <= threshold)
        return status

    else:  # convergence：SLOKind 只有三类，前面两支已排除
        # 只有 S5（/add 的 TDD 循环）才产出真轮次，其它阶段的 rounds 恒为 1，
        # 混进分母会让收敛率虚高——这里严格按阶段过滤。
        rounds = [
            int(e.get("rounds") or 1) for e in events if e.get("result") == "ok" and e.get("stage") == "S5"
        ]
        converged = sum(1 for value in rounds if value <= definition.max_rounds)
        status.samples = len(rounds)
        status.numerator = float(converged)
        status.denominator = float(len(rounds))
        status.actual = (converged / len(rounds)) if rounds else None
        status.note = f"仅统计 S5（/add）的成功执行；{definition.max_rounds} 轮内收敛计为达成"

    if status.samples < MIN_SAMPLES:
        status.met = None
        hint = f"样本不足（{status.samples} < {MIN_SAMPLES}），不判定"
        status.note = f"{hint}；{status.note}" if status.note else hint
        return status

    if status.actual is None:
        status.met = None
        return status

    status.met = status.actual >= definition.objective
    status.budget_total = round(status.denominator * (1 - definition.objective), 6)
    status.budget_consumed = round(status.denominator - status.numerator, 6)
    if status.budget_total and status.budget_total > 0:
        status.burn_rate = round(status.budget_consumed / status.budget_total, 4)
    else:  # 100% 目标：任何失败都算超支
        status.burn_rate = 0.0 if status.budget_consumed == 0 else float("inf")
    return status


def render_report(report: SLOReport) -> str:
    return report.render()
