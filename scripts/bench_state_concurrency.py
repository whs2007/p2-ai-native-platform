#!/usr/bin/env python3
"""状态并发基准：把「原子写 ≠ 并发安全」变成一条可复跑、可进 CI 的实测命令。

## 为什么需要它

批次 E 的核心证据是一次性手测：**6 进程 × 10 次写（应得 60），旧实现只剩 15 次、丢 75%，
六个进程全部打印 OK 零报错**。这类数字一旦只存在于汇报里，就无法复核，也无法防回归——
下一个人只能选择"相信"或"不信"。本脚本把它变成可复跑的实验：

    python scripts/bench_state_concurrency.py --mode naive --workers 6 --writes 10
    python scripts/bench_state_concurrency.py --mode cas   --workers 6 --writes 10

两种模式跑的是**同一份磁盘上的同一份数据**，差别只在写入方式：

- `naive`：读 JSON → 改内存 → 原子替换落盘。**没有锁、没有版本比对**——这正是批次 E
  之前的实现（`dump_json` 用临时文件 + `os.replace`，所以"文件不会读到半截"和
  "两次写会互相覆盖"同时成立）。
- `cas`：走 `StateStore.bump_round()`，即 `FileBackend` 的「锁内重读 revision → 比对 →
  不一致抛 `StateConflict` → 调用方重读重试」。

## 判据

`--mode cas` 下 `lost > 0` 一律退出码 1（这就是 M5 的机器判据）；`naive` 模式默认只报告
不判负——它本来就是用来展示缺陷的。要断言"旧实现确实会丢"，加 `--expect-loss`。

## 关于 `--jitter-ms`

默认 0：读-改-写窗口就是自然耗时，能否撞车取决于调度，**结果会有波动**（有时一次不丢，
这正是并发缺陷最容易被放过的原因）。给一个几毫秒的 jitter 会把窗口人为放大，用来稳定
复现机制；它放大的是"暴露概率"，不是"制造结果"——`cas` 模式在同样的 jitter 下依然是 0 丢失，
因为冲突会被检出并重试，而不是靠运气。
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

COUNTER_KEY = "BENCH"


# ---------------------------------------------------------------------- #
# 工作进程
# ---------------------------------------------------------------------- #
def _naive_write(path: Path, *, jitter_s: float) -> float:
    """旧实现：读 → 改 → 原子替换。返回本次耗时（秒）。"""
    from specflow.util import atomic_write_text

    start = time.perf_counter()
    try:
        payload = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (json.JSONDecodeError, UnicodeDecodeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    rounds = payload.get("rounds")
    if not isinstance(rounds, dict):
        rounds = {}
    if jitter_s > 0:
        time.sleep(jitter_s)
    rounds[COUNTER_KEY] = int(rounds.get(COUNTER_KEY) or 0) + 1
    payload["rounds"] = rounds
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return time.perf_counter() - start


def _cas_write(store: Any, state: Any, *, jitter_s: float, max_retries: int) -> tuple[float, int]:
    """CAS 写入：冲突就重读重试。返回 (耗时, 冲突次数)。"""
    from specflow.errors import StateConflict

    start = time.perf_counter()
    conflicts = 0
    if jitter_s > 0:
        time.sleep(jitter_s)
    while True:
        try:
            state.rounds[COUNTER_KEY] = int(state.rounds.get(COUNTER_KEY) or 0) + 1
            store.save(state)
            return time.perf_counter() - start, conflicts
        except StateConflict:
            conflicts += 1
            if conflicts > max_retries:
                raise
            state = store.load()


def _worker(args: argparse.Namespace) -> int:
    from specflow.engine.state import StateStore

    path = Path(args.path)
    jitter = max(0.0, float(args.jitter_ms) / 1000.0)
    samples: list[float] = []
    conflicts = 0
    errors = 0
    if args.mode == "cas":
        store = StateStore(path)
        state = store.load()
        for _ in range(args.writes):
            try:
                elapsed, seen = _cas_write(store, state, jitter_s=jitter, max_retries=args.max_retries)
            except Exception as exc:
                errors += 1
                print(f"[bench-worker] {type(exc).__name__}: {exc}", file=sys.stderr)
                state = store.load()
                continue
            conflicts += seen
            samples.append(elapsed)
    else:
        for _ in range(args.writes):
            try:
                samples.append(_naive_write(path, jitter_s=jitter))
            except Exception as exc:
                errors += 1
                print(f"[bench-worker] {type(exc).__name__}: {exc}", file=sys.stderr)

    payload = {
        "worker": args.wid,
        "mode": args.mode,
        "attempts": args.writes,
        "conflicts": conflicts,
        "errors": errors,
        "samples": [round(value * 1000, 3) for value in samples],
    }
    Path(args.out).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return 0


# ---------------------------------------------------------------------- #
# 主进程
# ---------------------------------------------------------------------- #
def _percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, round((len(ordered) - 1) * q))
    return ordered[index]


def _init_state(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {"schema_version": 3, "owner": "bench", "rounds": {}, "revision": 0}, ensure_ascii=False, indent=2
        )
        + "\n",
        encoding="utf-8",
    )


def _read_counter(path: Path) -> int:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    rounds = payload.get("rounds") if isinstance(payload, dict) else None
    if not isinstance(rounds, dict):
        return 0
    try:
        return int(rounds.get(COUNTER_KEY) or 0)
    except (TypeError, ValueError):
        return 0


def run(args: argparse.Namespace) -> dict[str, Any]:
    workdir = Path(args.dir) if args.dir else Path(tempfile.mkdtemp(prefix="specflow-bench-"))
    workdir.mkdir(parents=True, exist_ok=True)
    state_path = workdir / "state.json"
    _init_state(state_path)

    started = time.perf_counter()
    procs: list[tuple[subprocess.Popen[Any], Path]] = []
    for wid in range(args.workers):
        out = workdir / f"result-{wid}.json"
        cmd = [
            sys.executable,
            str(Path(__file__).resolve()),
            "--worker",
            "--mode",
            args.mode,
            "--path",
            str(state_path),
            "--writes",
            str(args.writes),
            "--wid",
            str(wid),
            "--out",
            str(out),
            "--jitter-ms",
            str(args.jitter_ms),
            "--max-retries",
            str(args.max_retries),
        ]
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        procs.append(
            (subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True), out)
        )

    # 全部进程都已启动后才逐个等待：并发窗口是"同时跑"，不是"排队跑"
    for proc, _ in procs:
        proc.communicate()
    elapsed = time.perf_counter() - started

    conflicts = 0
    errors = 0
    samples: list[float] = []
    for _proc, out in procs:
        try:
            data = json.loads(out.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            errors += 1
            continue
        conflicts += int(data.get("conflicts") or 0)
        errors += int(data.get("errors") or 0)
        samples.extend(float(item) for item in data.get("samples") or [])

    expected = args.workers * args.writes
    observed = _read_counter(state_path)
    lost = max(0, expected - observed)
    result: dict[str, Any] = {
        "mode": args.mode,
        "workers": args.workers,
        "writes_per_worker": args.writes,
        "expected": expected,
        "observed": observed,
        "lost": lost,
        "lost_pct": round(100.0 * lost / expected, 2) if expected else 0.0,
        "conflicts": conflicts,
        "errors": errors,
        "elapsed_s": round(elapsed, 3),
        "throughput_ops_s": round(expected / elapsed, 1) if elapsed > 0 else 0.0,
        "latency_ms": {
            "p50": round(_percentile(samples, 0.50), 2),
            "p95": round(_percentile(samples, 0.95), 2),
            "p99": round(_percentile(samples, 0.99), 2),
            "max": round(max(samples), 2) if samples else 0.0,
            "mean": round(statistics.fmean(samples), 2) if samples else 0.0,
        },
        "jitter_ms": args.jitter_ms,
        "workdir": str(workdir),
    }

    if not args.keep and not args.dir:
        import shutil as _shutil

        _shutil.rmtree(workdir, ignore_errors=True)
        result["workdir"] = "(已清理)"
    return result


def _print_text(result: dict[str, Any]) -> None:
    mode = result["mode"]
    title = "CAS（锁内版本比对）" if mode == "cas" else "naive（读-改-写，无锁无校验）"
    print(f"状态并发基准 · {title}")
    print(
        f"  {result['workers']} 进程 × {result['writes_per_worker']} 次写 = 应得 {result['expected']}，"
        f"实得 {result['observed']}，丢失 {result['lost']}（{result['lost_pct']}%）"
    )
    print(
        f"  冲突检出 {result['conflicts']} 次 · 错误 {result['errors']} 次 · "
        f"总耗时 {result['elapsed_s']}s · 吞吐 {result['throughput_ops_s']} ops/s"
    )
    lat = result["latency_ms"]
    print(f"  单次写延迟 p50 {lat['p50']}ms / p95 {lat['p95']}ms / p99 {lat['p99']}ms / max {lat['max']}ms")
    if result["jitter_ms"]:
        print(f"  注：jitter {result['jitter_ms']}ms 人为放大读写窗口（放大的是暴露概率，不是结果）")
    verdict = "PASS（零丢失）" if result["lost"] == 0 else f"FAIL（丢失 {result['lost']} 次）"
    if mode == "naive" and result["lost"] > 0:
        verdict = f"DEMO（预期内丢失 {result['lost']} 次）"
    print(f"  结论：{verdict}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="状态并发基准（naive 对照 / CAS 验证）")
    parser.add_argument("--mode", choices=("cas", "naive"), default="cas")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--writes", type=int, default=10)
    parser.add_argument("--dir", default=None, help="工作目录（默认临时目录，跑完清理）")
    parser.add_argument("--keep", action="store_true", help="保留工作目录便于事后查看 state.json")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--jitter-ms", type=float, default=0.0)
    parser.add_argument("--max-retries", type=int, default=50)
    parser.add_argument("--expect-loss", action="store_true", help="naive 模式下断言确实会丢（用于回归演示）")
    parser.add_argument("--worker", action="store_true", help="内部使用：以工作进程身份运行")
    parser.add_argument("--path", default="")
    parser.add_argument("--wid", type=int, default=0)
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)

    if args.worker:
        return _worker(args)

    if args.workers < 1 or args.writes < 1:
        print("--workers 与 --writes 必须 >= 1", file=sys.stderr)
        return 2

    result = run(args)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_text(result)

    if args.mode == "cas" and result["lost"] > 0:
        return 1
    if args.mode == "naive" and args.expect_loss and result["lost"] == 0:
        print("预期旧实现会丢更新，本次一次没丢：并发窗口未被撞上，重跑或加 --jitter-ms。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
