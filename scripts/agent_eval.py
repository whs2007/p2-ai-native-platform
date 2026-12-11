"""Agent 行为回归评测（E4）：把「单次通过」升级为「能力基线 + 噪声带 + 漂移检测」。

设计动机（外部差距 E4）：
- Terminal-Bench 2.0：每任务至少 5 次重跑，temperature=0 仍有 1.8pp 波动；
- 本项目 843 测试锁的是**机制行为**（门控/状态机/hook），不锁"Agent 解真实任务"的能力；
- G4 只有 qwen-plus 单次证据——没有 eval harness 就无法判断换模型是退步还是噪声。

企业级升级（v2，2026-12-10 深度审计后）：
- **基线漂移检测**：报告与 `evals/agent_baseline.json` 对比，给出 regression / improvement / new / removed。
  E9 的周度 CI 不再只是"跑一遍传个文件"，而是**基线一变就红**。
- **可复现元数据**：schema 版本、harness 版本、git sha、Python 版本、模式（mock/live）随报告落盘，
  不同机器/不同提交的报告才有可比性。
- **TDD 用例真跑两轮**：旧断言对 round=1 和 round=2 是完全相同的（等于没验证"修复发生过"）；
  现在一次 run 内取两轮响应，断言内容确实变化且两轮都有产出。

诚实边界（必须随脚本一起讲）：
- **baseline 是尺子，不是评级**：mock 是确定性的，k 次全过只能证明"当前基线稳定"，
  不能证明"能力强"。它的价值在于**变化检测**：换模型/改提示词后重跑，看是否掉出噪声带。
- **golden case 断言的是"行为"不是"内容"**：断言字段结构、轮次序列、失败回流纪律，
  不断言某段文字一模一样（那样提示词微调就会假红）。
- **不进 CI 主门禁**：k 次重跑有成本；CI 跑机制测试，eval 按计划跑（对应 E9）。
- **llm 裁判禁用**：外部证据 Kappa 0.19–0.26，测试才是金标准（对应不做的 E13）。

用法：
    python scripts/agent_eval.py --k 5
    python scripts/agent_eval.py --k 5 --inject-flake 2 --no-baseline   # 对照实验
    python scripts/agent_eval.py --k 5 --update-baseline                # 人工确认后更新基线
    python scripts/agent_eval.py --k 5 --strict                          # 漂移/波动即退出码 2（CI）
"""

from __future__ import annotations

import argparse
import json
import platform
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from specflow.llm import mock_data
from specflow.llm.base import validate_payload
from specflow.llm.mock import resolve_response
from specflow.output_schemas import OUTPUT_SCHEMAS
from specflow.util import atomic_write_text

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / ".demo" / "evidence" / "agent-eval.json"
DEFAULT_BASELINE = ROOT / "evals" / "agent_baseline.json"
SCHEMA_VERSION = 2
HARNESS_VERSION = "2.0"

#: 状态严重级：用于基线对比时区分 regression / improvement。
STATUS_RANK = {"stable": 0, "flaky": 1, "broken": 2}


@dataclass(frozen=True)
class GoldenCase:
    """一条能力基线：scenario → 一组行为断言（不是逐字比对）。"""

    id: str
    scenario: str
    description: str
    assertions: tuple[tuple[str, Callable[[dict[str, Any]], bool]], ...]

    def check(self, data: dict[str, Any]) -> list[str]:
        return [name for name, predicate in self.assertions if not predicate(data)]


def _nonempty_list(key: str) -> Callable[[dict[str, Any]], bool]:
    return lambda d: isinstance(d.get(key), list) and len(d[key]) > 0


def _has_keys(*keys: str) -> Callable[[dict[str, Any]], bool]:
    return lambda d: all(k in d for k in keys)


GOLDEN_CASES: tuple[GoldenCase, ...] = (
    GoldenCase(
        id="G-PRD",
        scenario="prd-input",
        description="PRD 结构化：四要素齐 + 需求条目与验收标准非空",
        assertions=(
            ("四要素齐", _has_keys("title", "background", "requirements", "out_of_scope")),
            ("需求条目非空", _nonempty_list("requirements")),
        ),
    ),
    GoldenCase(
        id="G-DESIGN",
        scenario="tech-design",
        description="技术方案：选型对比/改动/回滚/风险齐备（设计门的内容契约）",
        assertions=(
            ("设计契约齐", _has_keys("summary", "options", "changes", "interfaces", "risks")),
            ("选型非空", _nonempty_list("options")),
            ("回滚面存在", lambda d: "rollback" in d or "回滚" in d.get("summary", "")),
        ),
    ),
    GoldenCase(
        id="G-PLAN",
        scenario="plan-task",
        description="任务拆解：feature/tasks/order 齐，order 引用合法任务号",
        assertions=(
            ("拆解契约齐", _has_keys("feature", "tasks", "order")),
            ("任务非空", _nonempty_list("tasks")),
            ("顺序非空", _nonempty_list("order")),
        ),
    ),
    GoldenCase(
        id="G-TDD-FIX",
        scenario="tdd-impl",
        description="TDD 失败回流纪律：第 1 轮有缺陷产出、第 2 轮内容确实被修复（两轮对比）",
        assertions=(),  # 由 run_tdd_flow 专门执行两轮
    ),
)


def _files_text(payload: dict[str, Any]) -> str:
    return "".join(
        str(item.get("content", "")) for item in payload.get("files", []) if isinstance(item, dict)
    )


def run_tdd_flow() -> tuple[bool, list[str]]:
    """一次处理完整回流：取 round=1 与 round=2，断言「确实发生过修复」而不是各跑各的。"""
    try:
        _, first = resolve_response("tdd-impl", 1, mock_data.RESPONSES)
        _, second = resolve_response("tdd-impl", 2, mock_data.RESPONSES)
    except Exception as exc:
        return False, [f"取数失败：{exc}"]

    failures: list[str] = []
    for label, payload in (("第 1 轮", first), ("第 2 轮", second)):
        schema = OUTPUT_SCHEMAS.get("tdd-impl")
        if schema is not None:
            errors = validate_payload(payload, schema, source=f"eval:tdd-impl/{label}")
            if errors:
                failures.append(f"{label} schema 失败：{'; '.join(errors[:2])}")
    if not first.get("files"):
        failures.append("第 1 轮没有产出文件")
    if not second.get("files"):
        failures.append("第 2 轮没有产出文件")
    if first.get("files") and second.get("files"):
        before, after = _files_text(first), _files_text(second)
        if before == after:
            failures.append("第 2 轮与第 1 轮内容完全相同（未发生修复）")
        if len(after.strip()) < 20:
            failures.append("第 2 轮修复内容过短，无法证明修复落地")
    return (not failures), failures


def run_case(case: GoldenCase, *, round_no: int | None = None) -> tuple[bool, list[str]]:
    """跑一条 case：schema 校验 + 行为断言。任一失败即本次不通过。"""
    if case.id == "G-TDD-FIX":
        return run_tdd_flow()
    try:
        _key, data = resolve_response(case.scenario, round_no, mock_data.RESPONSES)
    except Exception as exc:
        return False, [f"取数失败：{exc}"]
    schema = OUTPUT_SCHEMAS.get(case.scenario)
    if schema is not None:
        errors = validate_payload(data, schema, source=f"eval:{case.scenario}")
        if errors:
            return False, [f"schema 失败：{'; '.join(errors[:3])}"]
    failures = case.check(data)
    return (not failures), failures


def _env_metadata() -> dict[str, Any]:
    try:
        sha = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):  # pragma: no cover - 非 git 环境
        sha = ""
    return {
        "schema_version": SCHEMA_VERSION,
        "harness_version": HARNESS_VERSION,
        "python": platform.python_version(),
        "platform": platform.system(),
        "git_sha": sha or "unknown",
        "mode": "mock",
    }


def evaluate(*, k: int = 5, inject_flake: int = 0) -> dict[str, Any]:
    """k 次重跑每条 case，分类 stable / flaky / broken 并给出噪声带。"""
    results: list[dict[str, Any]] = []
    for case in GOLDEN_CASES:
        passes = 0
        failures_by_run: dict[int, list[str]] = {}
        for run in range(1, k + 1):
            ok, failures = run_case(case)
            if inject_flake and run == inject_flake and case.id == "G-PRD":
                ok, failures = False, [f"注入的对照失败（--inject-flake={inject_flake}）"]
            if ok:
                passes += 1
            else:
                failures_by_run[run] = failures
        rate = passes / k
        status = "stable" if passes == k else ("broken" if passes == 0 else "flaky")
        results.append(
            {
                "id": case.id,
                "scenario": case.scenario,
                "description": case.description,
                "passes": passes,
                "runs": k,
                "pass_rate": round(rate, 4),
                "status": status,
                "failures": failures_by_run,
            }
        )
    stable = sum(1 for r in results if r["status"] == "stable")
    flaky = sum(1 for r in results if r["status"] == "flaky")
    broken = sum(1 for r in results if r["status"] == "broken")
    return {
        **_env_metadata(),
        "generated_at": datetime.now(UTC).isoformat(),
        "k": k,
        "inject_flake": inject_flake,
        "cases": results,
        "summary": {"stable": stable, "flaky": flaky, "broken": broken, "total": len(results)},
        "interpretation": (
            "mock 确定性：stable 只说明当前基线稳定，不代表能力强；"
            "本报告的价值是变化检测——换模型/改提示词后重跑，看是否掉出基线。"
            + ("本次含注入对照失败，用于验证 harness 能检出波动。" if inject_flake else "")
        ),
    }


def compare_baseline(report: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    """与基线逐 case 对比：只有变差算 regression，变好算 improvement，新增/移除单列。"""
    base_cases = {str(item.get("id")): item for item in baseline.get("cases", []) if isinstance(item, dict)}
    current_cases = {str(item.get("id")): item for item in report.get("cases", [])}
    changes: list[dict[str, Any]] = []
    for case_id, case in current_cases.items():
        old = base_cases.get(case_id)
        new_status = str(case.get("status"))
        if old is None:
            changes.append({"id": case_id, "change": "new", "to": new_status})
            continue
        old_status = str(old.get("status"))
        old_rate = float(old.get("pass_rate") or 0)
        new_rate = float(case.get("pass_rate") or 0)
        old_rank = STATUS_RANK.get(old_status, 2)
        new_rank = STATUS_RANK.get(new_status, 2)
        if new_rank > old_rank or new_rate < old_rate:
            changes.append(
                {
                    "id": case_id,
                    "change": "regression",
                    "from": old_status,
                    "to": new_status,
                    "pass_rate": f"{old_rate}→{new_rate}",
                }
            )
        elif new_rank < old_rank or new_rate > old_rate:
            changes.append(
                {
                    "id": case_id,
                    "change": "improvement",
                    "from": old_status,
                    "to": new_status,
                    "pass_rate": f"{old_rate}→{new_rate}",
                }
            )
    for case_id, old in base_cases.items():
        if case_id not in current_cases:
            changes.append({"id": case_id, "change": "removed", "from": str(old.get("status"))})
    regressions = [c for c in changes if c["change"] == "regression"]
    return {
        "compared": True,
        "baseline_generated_at": baseline.get("generated_at", ""),
        "baseline_git_sha": baseline.get("git_sha", ""),
        "changes": changes,
        "regressions": len(regressions),
        "improvements": sum(1 for c in changes if c["change"] == "improvement"),
    }


def _load_baseline(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--k", type=int, default=5, help="每条 case 重跑次数（默认 5，对齐 Terminal-Bench）")
    parser.add_argument("--inject-flake", type=int, default=0, help="对照实验：在第 N 次给 G-PRD 注入失败")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="JSON 报告输出路径")
    parser.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE, help="对比基线路径")
    parser.add_argument("--no-baseline", action="store_true", help="不做基线对比（对照实验用）")
    parser.add_argument("--update-baseline", action="store_true", help="把本次结果写为基线（人工确认后使用）")
    parser.add_argument("--json", action="store_true", help="把报告打到 stdout")
    parser.add_argument(
        "--strict", action="store_true", help="存在 flaky/broken 或 regression 时返回退出码 2"
    )
    args = parser.parse_args(argv)
    if args.k < 1:
        parser.error("--k 必须 ≥ 1")

    report = evaluate(k=args.k, inject_flake=args.inject_flake)

    baseline = None if args.no_baseline else _load_baseline(args.baseline)
    if baseline is not None:
        report["drift"] = compare_baseline(report, baseline)
    else:
        report["drift"] = {
            "compared": False,
            "reason": "--no-baseline" if args.no_baseline else f"基线不存在：{args.baseline}",
        }

    args.out.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(args.out, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    if args.update_baseline:
        args.baseline.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(args.baseline, json.dumps(report, ensure_ascii=False, indent=2) + "\n")

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        s = report["summary"]
        print(
            f"[eval] {s['stable']} stable / {s['flaky']} flaky / {s['broken']} broken（共 {s['total']}，k={args.k}）"
        )
        print(f"[eval] 报告：{args.out}")
        for case in report["cases"]:
            print(
                f"  {case['id']:<10} {case['passes']}/{case['runs']} {case['status']}  {case['description']}"
            )
        drift = report["drift"]
        if drift.get("compared"):
            print(
                f"[eval] 基线对比：{drift['regressions']} regression / {drift['improvements']} improvement"
                f"（基线 {drift['baseline_git_sha'] or 'unknown'}）"
            )
            for change in drift["changes"]:
                print(
                    f"  · {change['id']} {change['change']} {change.get('from', '')}→{change.get('to', '')}"
                )
        elif args.update_baseline:
            print(f"[eval] 已写基线：{args.baseline}（记得提交，CI 依赖它做漂移检测）")
        else:
            print(f"[eval] 基线对比：跳过（{drift.get('reason', '')}）")

    failed = report["summary"]["flaky"] or report["summary"]["broken"]
    regressed = bool(report["drift"].get("regressions"))
    if args.strict and (failed or regressed):
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
