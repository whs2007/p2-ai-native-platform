"""用真实模型在指定语言栈上跑一次 S5（/add），把「生成层多栈」跑成可复核的实测。

为什么需要这个脚本：mock 能证明**管线**支持多栈（写入范围、测试执行、失败回流），
但「模型会不会照栈的命名惯例写代码」只有 live 能回答。此前 A2 把这条记为
「生成层待 live 模型」——脚本就是把它变成一次可复现的实验：

    python scripts/live_s5_probe.py --lang go            # 需要 .env 里的 LLM_API_KEY
    python scripts/live_s5_probe.py --lang go --json out.json --keep

行为：
- 把 `fixtures/<lang>-s5` 复制到 `.tmp/live-s5-<lang>-<ts>/`（--keep 保留现场）；
- 用 live 客户端跑 TDDRunner.run_task，最多 --max-rounds 轮；
- 打印 JSON 报告：轮次、通过/总数、每轮失败项、写出的文件、耗时、模型名；
- 退出码 0 = pass；1 = needs_human/fail；2 = 配置不是 live（没有 key 就不假装跑过）。

不把它接进 CI：CI 没有模型凭证，接进去只会变成「永远 skip 的绿色装饰」。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from specflow.agents.loop import TDDRunner  # noqa: E402
from specflow.agents.verifier import Verifier  # noqa: E402
from specflow.config import Settings  # noqa: E402
from specflow.llm import get_llm  # noqa: E402

FIXTURES = {
    "go": ROOT / "fixtures" / "go-s5",
    "node": ROOT / "fixtures" / "node-s5",
    "python": ROOT / "fixtures" / "python-s5",
}

# Python 有两个任务变体，差别在**规模**而不在语言：
# - date：单函数 3 条验收，与 go-s5 / node-s5 同口径（默认）；
# - csv：demo-repo 的 import_plans，4 个验收点、跨表头/去重/跳过空行/日期解析，
#   用于回答「多验收点的真实任务能不能在 3 轮内收敛」，不用于跨栈对比。
PYTHON_FIXTURES = {
    "date": ROOT / "fixtures" / "python-s5",
    "csv": ROOT / "fixtures" / "demo-repo",
}

TASKS: dict[str, dict[str, Any]] = {
    "go": {
        "id": "T1",
        "title": "实现 ParsePlanDate",
        "desc": "把 YYYY-MM-DD 解析成 time.Time；空白与非 ISO 格式显式报错。",
        "files": ["plan_test.go", "plan_date.go"],
        "test_first": True,
        "estimate_h": 1.0,
        "acceptance": [
            "go test ./... 三条用例全绿",
            'ParsePlanDate("2026-11-01") 返回 2026-11-01',
            "空白字符串返回错误",
            "2026/11/01 这类非 ISO 格式返回错误",
        ],
    },
    "node": {
        "id": "T1",
        "title": "实现 parsePlanDate",
        "desc": "把 YYYY-MM-DD 解析成 UTC 零点的 Date；空白与非 ISO 格式抛错。",
        "files": ["plan.test.mjs", "plan_date.mjs"],
        "test_first": True,
        "estimate_h": 1.0,
        "acceptance": [
            "npm test 三条用例全绿",
            'parsePlanDate("2026-11-01") 的 ISO 日期为 2026-11-01',
            "空白字符串抛错",
            "2026/11/01 这类非 ISO 格式抛错",
        ],
    },
    "python-date": {
        "id": "T2",
        "title": "实现 parse_plan_date",
        "desc": "把 YYYY-MM-DD 解析成 datetime.date；空白与非 ISO 格式抛 ValueError。",
        "files": ["src/visit_plan/parse_date.py", "tests/test_parse_date.py"],
        "test_first": True,
        "estimate_h": 1.0,
        "acceptance": [
            "pytest -q tests/test_parse_date.py 三条用例全绿",
            'parse_plan_date("2026-11-01") 返回 datetime.date(2026, 11, 1)',
            "空串与纯空格抛 ValueError",
            "2026/11/01 这类非 ISO 格式抛 ValueError",
        ],
    },
    "python-csv": {
        "id": "T1",
        "title": "实现拜访计划 CSV 导入",
        "desc": "实现 import_plans：表头校验、按 store_code 去重、跳过空行、日期解析。",
        "files": ["src/visit_plan/importer.py", "tests/test_importer.py"],
        "test_first": True,
        "estimate_h": 1.5,
        "acceptance": [
            "pytest -q tests/test_importer.py 全绿",
            "重复 store_code 只保留首次出现",
            "空白行与纯分隔行被跳过",
            "缺表头/空文件抛 ValueError",
        ],
    },
}


def _ensure_go_on_path() -> None:
    """本机便携 Go（.tools/go/bin）自动入 PATH；没有就依赖系统 go。"""
    candidate = ROOT / ".tools" / "go" / "bin"
    if candidate.is_dir():
        os.environ["PATH"] = str(candidate) + os.pathsep + os.environ.get("PATH", "")


def _isolate_go_cache(workdir: Path) -> None:
    """把 go 的构建缓存与临时目录指到本次实验自己的目录。

    为什么必须做：某些机器上 %LOCALAPPDATA%/go-build 的缓存条目是坏的，
    `go test` 会在启动阶段报 `Access is denied`，一个用例都跑不起来——
    Verifier 于是只能报「0/0 失败」，看起来像模型写错了代码。
    真跑过一次才分清：模型代码本身是 `ok`，失败的是 go 自己的缓存清理。
    """
    cache = workdir / ".probe" / "gocache"
    tmp = workdir / ".probe" / "gotmp"
    cache.mkdir(parents=True, exist_ok=True)
    tmp.mkdir(parents=True, exist_ok=True)
    os.environ["GOCACHE"] = str(cache)
    os.environ["GOTMPDIR"] = str(tmp)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="live 模型 S5 多栈实测")
    parser.add_argument("--lang", choices=sorted(FIXTURES), default="go")
    parser.add_argument(
        "--task",
        default="",
        help="python 栈的任务变体：date（单函数，与 go/node 同口径，默认）/ csv（demo-repo 大任务）",
    )
    parser.add_argument("--max-rounds", type=int, default=3)
    parser.add_argument("--json", default="", help="报告落盘路径（可选）")
    parser.add_argument("--keep", action="store_true", help="保留临时仓库现场")
    parser.add_argument("--workdir", default="", help="指定工作目录（默认 .tmp/ 下带时间戳）")
    args = parser.parse_args(argv)

    if args.lang == "go":
        _ensure_go_on_path()

    fixture = FIXTURES[args.lang]
    # python 的任务按变体查（`python` 本身没有同名任务键），其余语言一一对应。
    task = TASKS.get(args.lang)
    task_variant = args.task
    if args.lang == "python":
        variant = args.task or "date"
        if variant not in PYTHON_FIXTURES:
            parser.error(f"--task 只能是 {sorted(PYTHON_FIXTURES)}")
        fixture = PYTHON_FIXTURES[variant]
        task = TASKS[f"python-{variant}"]
        task_variant = variant
    assert task is not None

    stamp = time.strftime("%Y%m%d-%H%M%S")
    workdir = (
        Path(args.workdir).expanduser().resolve()
        if args.workdir
        else ROOT / ".tmp" / f"live-s5-{args.lang}-{task_variant or 'main'}-{stamp}"
    )
    if workdir.exists():
        shutil.rmtree(workdir)
    shutil.copytree(fixture, workdir)
    if args.lang == "go":
        _isolate_go_cache(workdir)

    settings = Settings.load(
        project_dir=workdir,
        overrides={
            "LLM_MODE": "live",
            "PLATFORM_MODE": "mock",
            "SPECFLOW_OWNER": "probe",
            "LLM_CACHE": "0",
        },
    )
    if settings.effective_llm_mode != "live":
        print("配置不是 live（没有 LLM_API_KEY？），不假装跑过 —— 先配置 .env。", file=sys.stderr)
        return 2

    settings.ensure_spec_dirs()
    extra = ["-work"] if args.lang == "go" else []
    runner = TDDRunner(
        settings,
        None,
        None,
        get_llm(settings),
        None,
        verifier=Verifier(extra_args=extra),
    )

    if args.lang == "node" and os.name == "nt":
        print("Windows 上 npm.cmd 需 shell，网关不提供 shell 通道（ADR-028）——换 POSIX 跑。", file=sys.stderr)
        return 2

    started = time.perf_counter()
    outcome = runner.run_task(task, max_rounds=args.max_rounds)
    elapsed = time.perf_counter() - started

    written = sorted(
        path.relative_to(workdir).as_posix()
        for path in workdir.rglob("*")
        if path.is_file() and ".spec" not in path.parts
    )
    report = {
        "lang": args.lang,
        "task": task["title"],
        "task_variant": task_variant,
        "model": settings.llm_model,
        "verdict": outcome.verdict,
        "rounds": outcome.rounds,
        "passed": outcome.passed,
        "total": outcome.total,
        "rounds_detail": [
            {
                "event": event["event"],
                "round": event.get("round"),
                "failure_items": event.get("failure_items") or [],
                "passed": event.get("passed"),
                "total": event.get("total"),
            }
            for event in outcome.events
            if event["event"] in {"fail", "pass"}
        ],
        "test_files": outcome.test_files,
        "impl_files": outcome.impl_files,
        "elapsed_s": round(elapsed, 2),
        "workdir": str(workdir),
        "kept": bool(args.keep or args.workdir),
        "files_written": [rel for rel in written if rel.endswith((".go", ".mjs", ".js", ".py"))],
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.json:
        Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if not args.keep and not args.workdir:
        shutil.rmtree(workdir, ignore_errors=True)
    return 0 if outcome.verdict == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
