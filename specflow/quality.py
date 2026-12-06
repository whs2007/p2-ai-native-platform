"""质量门槛：覆盖率解析与判定。

设计取舍：

- **不引运行时依赖**：只解析 `pytest --cov` 的输出，`pytest-cov` 是 dev 档；
  没装插件时返回 `unsupported`，而不是伪造一个通过率（ADR-001 零依赖默认档）。
- **门槛默认关闭**：`SPECFLOW_COVERAGE_MIN=0` 表示不设门槛，行为与之前完全一致；
  设成 60 就真的会因 59% 失败——门槛的意义是能红，不是好看。
"""

from __future__ import annotations

import importlib.util
import re
from dataclasses import dataclass

__all__ = ["CoverageVerdict", "coverage_plugin_available", "evaluate", "parse_total"]

#: pytest-cov 的汇总行：`TOTAL    1234     56    95%`（列数随 --cov-report 变化，只认 TOTAL 与百分号）
_TOTAL_RE = re.compile(r"^TOTAL\s+.*?(\d+)%\s*$", re.MULTILINE)


@dataclass(frozen=True)
class CoverageVerdict:
    status: str  # disabled | unsupported | passed | failed
    minimum: float
    total: float | None = None
    detail: str = ""

    @property
    def passed(self) -> bool:
        return self.status in {"disabled", "passed", "unsupported"}

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "minimum": self.minimum,
            "total": self.total,
            "detail": self.detail,
        }


def coverage_plugin_available() -> bool:
    """pytest-cov 是否可用（只探测，不导入，避免拖慢启动）。"""
    return importlib.util.find_spec("pytest_cov") is not None


def parse_total(output: str) -> float | None:
    """从 pytest-cov 输出里取总覆盖率；取不到返回 None（不猜 0）。"""
    match = _TOTAL_RE.search(output or "")
    if match is None:
        return None
    return float(match.group(1))


def evaluate(output: str, minimum: float) -> CoverageVerdict:
    """按门槛判定覆盖率；`minimum<=0` 视为关闭。"""
    if minimum <= 0:
        return CoverageVerdict(status="disabled", minimum=0.0, detail="未设置 SPECFLOW_COVERAGE_MIN")
    total = parse_total(output)
    if total is None:
        return CoverageVerdict(
            status="unsupported",
            minimum=minimum,
            detail="输出中没有 TOTAL 覆盖率行（未启用 --cov 或报告格式不匹配）",
        )
    if total < minimum:
        return CoverageVerdict(
            status="failed",
            minimum=minimum,
            total=total,
            detail=f"覆盖率 {total:.0f}% 低于门槛 {minimum:.0f}%",
        )
    return CoverageVerdict(
        status="passed", minimum=minimum, total=total, detail=f"覆盖率 {total:.0f}% ≥ {minimum:.0f}%"
    )
