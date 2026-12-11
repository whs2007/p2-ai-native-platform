"""并发与竞态：审计链、作业状态机、跨进程写锁、原子写在争抢下的行为。

这类缺陷在单线程测试里永远暴露不出来：`seq` 重复、`prev_hash` 断裂、两次迁移都「成功」、
半个 JSON 落盘——都必须真并发才能复现。
"""

from __future__ import annotations

import gc
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from specflow.artifacts.lock import FileLock
from specflow.engine.state import State, StateStore
from specflow.enterprise.audit import AuditContention, AuditLog
from specflow.enterprise.jobs import RUNNING, IllegalJobTransition, JobStore
from specflow.errors import LockBusy, StateConflict

REPO_ROOT = Path(__file__).resolve().parents[2]

#: 多进程审计写入的 worker。用独立脚本而不是 multiprocessing：
#: Windows 上 spawn 需要可导入的模块路径，测试模块不在包内，容易踩坑。
PROCESS_WORKER = """
import sys
from pathlib import Path

sys.path.insert(0, r"__ROOT__")

from specflow.enterprise.audit import AuditContention, AuditLog

log = AuditLog(Path(r"__AUDIT__"))
tag = sys.argv[1]
count = 0
for index in range(5):
    try:
        log.emit(action=f"proc.{tag}.{index}", actor=tag, resource="concurrency")
        count += 1
    except AuditContention:
        pass
print(count)
"""


# ---------------------------------------------------------------------- #
# 审计链：并发写入不能产生重复 seq 或断裂的 prev_hash
# ---------------------------------------------------------------------- #
def test_concurrent_audit_appends_keep_chain_contiguous(tmp_path: Path) -> None:
    root = tmp_path / "audit"
    errors: list[BaseException] = []

    def worker(tag: str) -> None:
        log = AuditLog(root)
        for index in range(5):
            try:
                log.emit(action=f"th.{tag}.{index}", actor=tag, resource="concurrency")
            except AuditContention:
                continue  # 竞争超时是设计内的（ADR-013：写不进去就拒绝）
            except BaseException as exc:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(f"t{i}",)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert not errors, errors
    log = AuditLog(root)
    result = log.verify()
    assert result["ok"] is True, result
    seqs = [event["seq"] for event in log.iter_events()]
    assert seqs == list(range(1, len(seqs) + 1)), seqs
    # 至少每条线程成功写入一次，否则说明锁竞争过激、测试没验证到真实并发
    assert len(seqs) >= 4


def test_two_processes_sharing_audit_dir_keep_chain_intact(tmp_path: Path) -> None:
    audit_dir = tmp_path / "audit"
    script = tmp_path / "emit_worker.py"
    script.write_text(
        PROCESS_WORKER.replace("__ROOT__", str(REPO_ROOT)).replace("__AUDIT__", str(audit_dir)),
        encoding="utf-8",
    )

    procs = [
        subprocess.Popen(
            [sys.executable, str(script), tag],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for tag in ("p1", "p2")
    ]
    outputs = []
    for proc in procs:
        out, err = proc.communicate(timeout=180)
        assert proc.returncode == 0, err
        outputs.append(int(out.strip() or 0))

    log = AuditLog(audit_dir)
    result = log.verify()
    assert result["ok"] is True, result
    seqs = [event["seq"] for event in log.iter_events()]
    assert seqs == list(range(1, len(seqs) + 1)), seqs
    assert sum(outputs) == len(seqs), (outputs, len(seqs))


# ---------------------------------------------------------------------- #
# 锁回收：持有者进程已死才允许偷；活进程的锁永不偷（ADR-013 补丁）
# ---------------------------------------------------------------------- #
def test_stale_lock_with_dead_pid_is_reclaimed(tmp_path: Path) -> None:
    """锁文件里的 pid 已死：即使 TTL 未到也立即回收，不等满 5s。"""
    import socket

    from specflow.enterprise import audit as audit_module

    root = tmp_path / "audit"
    root.mkdir(parents=True)
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=30)
    dead_pid = proc.pid
    # Popen 对象持有子进程句柄：句柄不关，Windows 上 OpenProcess 仍会成功
    del proc
    gc.collect()
    assert not audit_module._pid_alive(dead_pid)
    lock = root / ".chain.lock"
    lock.write_text(
        json.dumps({"pid": dead_pid, "host": socket.gethostname(), "ts": time.time()}),
        encoding="utf-8",
    )
    log = audit_module.AuditLog(root)
    started = time.monotonic()
    assert log._acquire() is True
    assert time.monotonic() - started < 2, "死进程的锁应当被立即回收"
    log._release()


def test_alive_holder_lock_is_never_stolen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """持有者进程还活着：墙钟 TTL 到点也不偷，等待方走 contention 拒绝路径。

    背景：慢 FS（杀软实时扫描）会让单次 emit 突破 5s，按墙钟偷锁会重复 seq。
    """
    import os
    import socket

    from specflow.enterprise import audit as audit_module

    monkeypatch.setattr(audit_module, "LOCK_STALE_SECONDS", 0.3)
    root = tmp_path / "audit"
    root.mkdir(parents=True)
    lock = root / ".chain.lock"
    lock.write_text(
        json.dumps({"pid": os.getpid(), "host": socket.gethostname(), "ts": time.time() - 3600}),
        encoding="utf-8",
    )
    log = audit_module.AuditLog(root)
    with pytest.raises(audit_module.AuditContention):
        log.emit(action="probe", actor="test")
    # 锁文件没被偷走，仍在
    assert lock.is_file()
    # 走 release 的重试路径清掉它，避免污染其它用例
    os.remove(lock)


# ---------------------------------------------------------------------- #
# 作业状态机：并发迁移只能有一个赢家
# ---------------------------------------------------------------------- #
def test_concurrent_job_transition_has_single_winner(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "jobs")
    job = store.create("run-concurrent")
    outcomes: list[str] = []
    barrier = threading.Barrier(4)

    def worker() -> None:
        barrier.wait()
        try:
            store.transition(job.job_id, RUNNING, by="tester")
            outcomes.append("ok")
        except IllegalJobTransition:
            outcomes.append("illegal")

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert outcomes.count("ok") == 1, outcomes
    assert outcomes.count("illegal") == 3, outcomes

    record = store.get(job.job_id)
    assert record.state == RUNNING
    assert [item["to"] for item in record.history] == ["queued", "running"]


def test_separate_job_store_instances_still_serialize(tmp_path: Path) -> None:
    """不同进程/实例共享同一目录时，靠文件互斥也能挡住重复迁移。"""
    root = tmp_path / "jobs"
    job = JobStore(root).create("run-shared")
    outcomes: list[str] = []
    barrier = threading.Barrier(3)

    def worker() -> None:
        # 每个线程各自 new 一个 JobStore：实例级 threading.Lock 帮不上忙，
        # 只能靠 _FileMutex（O_EXCL）兜住。
        store = JobStore(root)
        barrier.wait()
        try:
            store.transition(job.job_id, RUNNING, by="tester")
            outcomes.append("ok")
        except IllegalJobTransition:
            outcomes.append("illegal")

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert outcomes.count("ok") == 1, outcomes


# ---------------------------------------------------------------------- #
# 跨进程写锁：同一产物只能有一个持有者
# ---------------------------------------------------------------------- #
def test_file_lock_single_holder_under_contention(tmp_path: Path) -> None:
    lock_path = tmp_path / "locks" / "design.md.lock"
    outcomes: list[str] = []
    barrier = threading.Barrier(2)

    def worker(tag: str) -> None:
        lock = FileLock(lock_path, "design.md", f"owner-{tag}", f"session-{tag}")
        barrier.wait()
        try:
            lock.acquire()
        except LockBusy:
            outcomes.append("busy")
            return
        try:
            outcomes.append("ok")
            time.sleep(0.05)
        finally:
            lock.release()

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert sorted(outcomes) == ["busy", "ok"], outcomes
    assert not lock_path.exists(), "释放后不应残留锁文件"


# ---------------------------------------------------------------------- #
# 并发写：不产生非法 JSON，**且不丢更新**
# ---------------------------------------------------------------------- #
def test_lock_release_retries_when_file_is_momentarily_busy(tmp_path: Path, monkeypatch) -> None:
    """释放锁时撞上"文件正被别人读"必须重试，不能静默失败。

    静默失败的后果不是"少删一个文件"：锁文件会残留到 TTL 到期，期间所有写者
    只能干等——实测 6 进程 × 10 次写会从 1 秒退化成 180 秒超时，看起来像死锁。
    """
    lock_path = tmp_path / "state.lock"
    lock = FileLock(lock_path, artifact="state", owner="tester", session_id="ses_test")
    lock.acquire()
    assert lock_path.exists()

    real_unlink = Path.unlink
    calls = {"n": 0}

    def flaky(self, *args, **kwargs):
        if Path(self) == lock_path and calls["n"] < 2:
            calls["n"] += 1
            raise PermissionError(32, "file in use")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", flaky)
    lock.release()

    assert calls["n"] == 2, "应重试直到成功"
    assert not lock_path.exists(), "重试后锁必须真的被删除"


def test_concurrent_state_saves_lose_no_updates(tmp_path: Path) -> None:
    """三个线程各写 15 次，每个线程的计数必须一次不丢。

    批次 E 之前这条测试只断言"读侧拿到的永远是合法 JSON"——那是个弱得多的
    性质：`os.replace` 本来就不会留半截文件，但**两份改动仍会互相覆盖**。
    现在每个 writer 都按「读最新 → 改 → 写，冲突则重试」来写（真实调用方的
    写法），于是这条测试同时锁住了三件事：文件不半截、更新不丢、冲突可重试。
    """
    path = tmp_path / "state.json"
    StateStore(path).load()
    stop = threading.Event()
    corrupt: list[str] = []
    write_errors: list[str] = []

    def writer(tag: str) -> None:
        store = StateStore(path)
        for index in range(15):
            for _attempt in range(200):  # 冲突就重读重试；上限防止死循环
                try:
                    state = store.load()
                    state.owner = f"writer-{tag}"
                    state.last_command = f"cmd-{index}"
                    state.advance("S3")
                    # 每个 writer 在同一个 dict 里记自己的写入次数——
                    # 丢更新时这些计数会互相覆盖，是"零丢失"的直接证据
                    state.rounds[tag] = int(state.rounds.get(tag) or 0) + 1
                    store.save(state)
                    break
                except StateConflict:
                    continue
            else:
                write_errors.append(f"{tag}-{index}: 重试 200 次仍冲突")
                return

    def reader() -> None:
        from specflow.util import load_json

        while not stop.is_set():
            # 走生产同款读法（load_json 内含 Windows replace 竞争重试）；
            # 间隔模拟真实轮询负载，纯空转会让 Windows replace 永远抢不到窗口
            payload = load_json(path, None)
            if payload is not None and not isinstance(payload, dict):
                corrupt.append(f"顶层不是对象：{type(payload).__name__}")
                return
            time.sleep(0.001)

    readers = [threading.Thread(target=reader) for _ in range(2)]
    writers = [threading.Thread(target=writer, args=(f"w{i}",)) for i in range(3)]
    for thread in readers + writers:
        thread.start()
    for thread in writers:
        thread.join(timeout=90)
    stop.set()
    for thread in readers:
        thread.join(timeout=30)

    assert not corrupt, corrupt
    assert not write_errors, write_errors
    final = json.loads(path.read_text(encoding="utf-8"))
    assert final["stage"] == "S3"
    # 核心断言：45 次写入一次不丢
    assert final["rounds"] == {"w0": 15, "w1": 15, "w2": 15}, final["rounds"]


@pytest.mark.parametrize("workers", [2, 4])
def test_atomic_write_leaves_no_temp_files(tmp_path: Path, workers: int) -> None:
    path = tmp_path / "data.json"

    def worker(tag: str) -> None:
        from specflow.util import atomic_write_text

        for index in range(10):
            atomic_write_text(path, json.dumps({"tag": tag, "index": index}))

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    leftovers = [item.name for item in tmp_path.iterdir() if item.name.startswith(".data.json.")]
    assert leftovers == [], leftovers
    assert isinstance(json.loads(path.read_text(encoding="utf-8")), dict)
