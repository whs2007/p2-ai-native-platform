"""规格↔计划↔任务↔代码 的一致性/覆盖分析（E3）：从"格式一致"走到"语义一致"。

设计动机（外部差距 E3）：
- Spec Kit `/speckit.analyze` 做跨产物只读检查；社区 checklist 要求"需求→任务→测试追溯矩阵"；
- 本项目已有产物 schema 强校验 + 文档一致性 CI（check_docs 查 ADR 编号），
  但那是**格式一致**；本脚本补**语义一致**：design 的改动路径是否进了 tasks？
  task 是否都有测试文件与 TDD 报告覆盖？

检查规则（每条都可定位到具体条目，并给修复建议）：
- M1–M3 输入缺失：design / tasks / tdd-report 任一缺失 → 直接判失败。
  旧实现缺文件时按空附录比对，结论是「一致性检查通过」——这是**假绿**，比漏检更危险。
- C1 design.changes[].path ⊆ tasks.tasks[].files[]：设计要改的文件，任务里必须有去处。
- C2 每个 task 至少有一个 test 文件（test_* / *_test / tests/ 路径）：测试先行纪律的静态证据。
- C3 tasks 里的每个 task id 都在 tdd-report.tasks 里出现：任务不漏跑。
- C4 tasks.order 覆盖全部 task id：顺序表漏任务会让执行器少跑（error）。
- C5 tdd-report.tasks 里的 id 都存在于 tasks：孤儿报告说明产物对不上（warning）。

诚实边界：
- **静态关联，靠产物附录约定**：C1 按文件路径字符串比对（规范化 / 去 ./ / Windows 大小写不敏感），
  重命名后会产生"缺口"假红——此时要重跑 design 而不是放宽检查；C2 只查"有没有测试文件"，
  不证明测试质量（质量由 pytest 与 Verifier 保证）。
- **只读检查，不改产物、不进门控**：报告缺口，由人决定补哪个阶段；默认不动状态机。
- **不做语义等价判断**：design 里写了"用方案 A"但 tasks 写"用方案 B"，本脚本抓不到——
  那是 NL 语义理解，和有意不做的 #15 一样不做。

用法：
    python scripts/analyze.py                    # 对当前目录 .spec 分析
    python scripts/analyze.py --repo .demo/visit-import --json
    python scripts/analyze.py --strict           # 有 error 级缺口时退出码 2
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from specflow.artifacts.store import ArtifactStore
from specflow.config import Settings
from specflow.util import atomic_write_text

#: 规则登记表：严重级 + 一句话说明 + 修复建议（报告里直接给人看）。
RULES: dict[str, dict[str, str]] = {
    "M1": {"severity": "error", "desc": "design.md 缺失", "fix": "先跑 /tech-design 产出设计"},
    "M2": {"severity": "error", "desc": "tasks.md 缺失", "fix": "先跑 /plan-task 拆任务"},
    "M3": {"severity": "error", "desc": "tdd-report.md 缺失", "fix": "先跑 /tdd-impl 并让 Verifier 出报告"},
    "C1": {"severity": "error", "desc": "design 改动路径未进 tasks", "fix": "补任务或重跑 design"},
    "C2": {"severity": "error", "desc": "任务未挂测试文件", "fix": "为任务补测试文件，遵守测试先行"},
    "C3": {"severity": "error", "desc": "任务未在 TDD 报告中覆盖", "fix": "重跑 /tdd-impl 覆盖该任务"},
    "C4": {"severity": "error", "desc": "tasks.order 漏掉任务", "fix": "把漏掉的任务 id 补进 order"},
    "C5": {
        "severity": "warning",
        "desc": "TDD 报告含 tasks 中不存在的任务",
        "fix": "核对产物是否来自同一次拆解",
    },
}

_WINDOWS = os.name == "nt"


def _norm_path(value: Any) -> str:
    text = str(value or "").replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    return text.rstrip("/")


def _path_key(value: Any) -> str:
    """比对键：Windows 文件系统大小写不敏感，比对也应按不敏感处理。"""
    text = _norm_path(value)
    return text.casefold() if _WINDOWS else text


def _appendix(store: ArtifactStore, name: str, findings: list[dict[str, str]]) -> dict[str, Any] | None:
    artifact = store.load_or_none(name)
    if artifact is None:
        return None
    try:
        return artifact.appendix() or {}
    except Exception as exc:
        findings.append(_finding("C0", f"{name} 附录无法解析：{exc}"))
        return None


def _finding(rule: str, detail: str) -> dict[str, str]:
    meta = RULES.get(rule, {"severity": "error", "desc": rule, "fix": ""})
    return {
        "rule": rule,
        "severity": meta["severity"],
        "detail": detail,
        "fix": meta["fix"],
    }


def analyze_repo(repo: Path) -> dict[str, Any]:
    settings = Settings.load(repo)
    if not settings.spec_dir.is_dir():
        return {
            "repo": str(repo),
            "error": "not_a_specflow_repo",
            "ok": False,
            "findings": [],
            "inputs": {"design_changes": 0, "tasks": 0, "tdd_tasks": 0, "missing": []},
        }

    store = ArtifactStore(settings)
    findings: list[dict[str, str]] = []

    design = _appendix(store, "design.md", findings)
    tasks = _appendix(store, "tasks.md", findings)
    tdd = _appendix(store, "tdd-report.md", findings)
    missing = [
        name
        for name, value in (("design.md", design), ("tasks.md", tasks), ("tdd-report.md", tdd))
        if value is None
    ]
    for rule, name in (("M1", "design.md"), ("M2", "tasks.md"), ("M3", "tdd-report.md")):
        if name in missing:
            findings.append(_finding(rule, f"{name} 不存在，无法做一致性比对"))

    design_paths: set[str] = set()
    design_display: dict[str, str] = {}
    task_paths: set[str] = set()
    task_rows: list[dict[str, Any]] = []
    covered_ids: set[str] = set()
    task_ids: list[str] = []
    order_ids: list[str] = []

    if design is not None:
        for change in design.get("changes", []) or []:
            if not isinstance(change, dict):
                continue
            raw = _norm_path(change.get("path"))
            if raw:
                key = _path_key(raw)
                design_paths.add(key)
                design_display.setdefault(key, raw)

    if tasks is not None:
        task_rows = [t for t in (tasks.get("tasks") or []) if isinstance(t, dict)]
        for task in task_rows:
            task_id = str(task.get("id") or "")
            if task_id:
                task_ids.append(task_id)
            for raw in task.get("files") or []:
                key = _path_key(raw)
                if key:
                    task_paths.add(key)
        order_ids = [str(item) for item in (tasks.get("order") or [])]

    # C1：design.changes[].path ⊆ tasks.tasks[].files[]
    if design is not None and tasks is not None:
        for key in sorted(design_paths - task_paths):
            findings.append(
                _finding("C1", f"design 改动 {design_display.get(key, key)} 未出现在任何任务的 files 中")
            )

    # C2：每个 task 至少一个测试文件（静态证据，不证明质量）
    for task in task_rows:
        files = [_norm_path(f) for f in (task.get("files") or [])]
        has_test = any(
            "test" in [part.casefold() for part in Path(f).parts]
            or Path(f).name.startswith("test_")
            or Path(f).name.endswith("_test.py")
            for f in files
        )
        if not has_test:
            findings.append(_finding("C2", f"任务 {task.get('id')} 未挂任何测试文件"))

    # C3：tasks 里每个 id 都在 tdd-report.tasks 里出现
    if tdd is not None:
        for item in tdd.get("tasks", []) or []:
            if isinstance(item, dict):
                covered_ids.add(str(item.get("id") or item.get("task_id") or ""))
            else:
                covered_ids.add(str(item))
        covered_ids.discard("")
        for task_id in task_ids:
            if task_id and task_id not in covered_ids:
                findings.append(_finding("C3", f"任务 {task_id} 未在 tdd-report 中找到覆盖记录"))

        # C5：tdd-report 里的 id 必须存在于 tasks（孤儿报告 = 产物对不上）
        if tasks is not None:
            for orphan in sorted(covered_ids - set(task_ids)):
                findings.append(_finding("C5", f"tdd-report 覆盖了 tasks 中不存在的任务 {orphan}"))

    # C4：order 必须覆盖全部 task id（漏任务会让执行器少跑）
    if tasks is not None:
        for missing_id in [task_id for task_id in task_ids if task_id not in set(order_ids)]:
            findings.append(_finding("C4", f"tasks.order 未包含任务 {missing_id}"))

    errors = sum(1 for item in findings if item["severity"] == "error")
    warnings = sum(1 for item in findings if item["severity"] == "warning")
    return {
        "repo": str(repo),
        "inputs": {
            "design_changes": len(design_paths),
            "tasks": len(task_rows),
            "tdd_tasks": len(covered_ids),
            "missing": missing,
        },
        "summary": {"errors": errors, "warnings": warnings},
        "findings": findings,
        "ok": errors == 0,
        "rules": {key: meta["desc"] for key, meta in RULES.items()},
        "note": "静态关联检查，非语义等价；C2 只证明存在测试文件，不证明测试质量",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="目标仓库（默认当前目录）")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict", action="store_true", help="有 error 级缺口时返回退出码 2")
    parser.add_argument("--out", type=Path, default=None, help="可选：把报告写成 JSON 文件")
    args = parser.parse_args(argv)

    report = analyze_repo(args.repo.resolve())
    if report.get("error") == "not_a_specflow_repo":
        print(f"[analyze] {args.repo} 不是 specflow 仓库（缺少 .spec 目录）", file=sys.stderr)
        return 3

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(args.out, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        inputs = report["inputs"]
        summary = report["summary"]
        print(
            f"[analyze] design 改动 {inputs['design_changes']} / 任务 {inputs['tasks']} "
            f"/ TDD 覆盖 {inputs['tdd_tasks']} → {summary['errors']} error / {summary['warnings']} warning"
        )
        if inputs["missing"]:
            print(f"  缺失输入：{', '.join(inputs['missing'])}")
        for finding in report["findings"]:
            mark = "✗" if finding["severity"] == "error" else "!"
            print(f"  {mark} [{finding['rule']}] {finding['detail']}")
            if finding["fix"]:
                print(f"      修复：{finding['fix']}")
        if report["ok"] and not report["findings"]:
            print("  一致性检查通过（静态关联，非语义等价）")
    if args.strict and not report["ok"]:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
