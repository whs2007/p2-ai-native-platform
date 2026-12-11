"""状态写入的并发语义：CAS、冲突、重试、换代（批次 E）。

这里测的不是"能不能写入"，而是**两个写者交错时会发生什么**——
那才是并发缺陷真正藏身的地方。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from conftest import hook_env, run_cli

from specflow.engine.backend import FileBackend, StateSnapshot
from specflow.engine.state import State, StateStore
from specflow.errors import GateBlocked, StateConflict


# ---------------------------------------------------------------------- #
# 核心：迟到的写者必须被拒绝，而不是覆盖
# ---------------------------------------------------------------------- #
def test_stale_writer_is_rejected_not_merged(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    first = StateStore(path)
    first.load()

    second = StateStore(path)
    second.load()  # 与 first 同代

    second.state.stage = "S3"
    second.save(second.state)  # 先写者成功

    first.state.stage = "S5"
    with pytest.raises(StateConflict) as excinfo:
        first.save(first.state)

    # 盘上必须还是 second 的结果——这是"拒绝覆盖"而非"合并"的证据
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["stage"] == "S3"
    assert excinfo.value.expected > excinfo.value.actual


def test_conflict_message_carries_evidence(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    a = StateStore(path)
    a.load()
    b = StateStore(path)
    b.load()
    b.state.last_command = "run /tech-design"
    b.save(b.state)

    with pytest.raises(StateConflict) as excinfo:
        a.save(a.state)

    text = excinfo.value.render()
    # 只说"冲突了"没有用：必须给出"盘上是谁改的"这条线索
    assert "run /tech-design" in text
    assert "rev=" in text
    assert excinfo.value.exit_code == 2


def test_retry_after_conflict_succeeds(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    a = StateStore(path)
    a.load()
    b = StateStore(path)
    b.load()
    b.state.stage = "S3"
    b.save(b.state)

    with pytest.raises(StateConflict):
        a.save(a.state)

    # 正确应对：重读 → 再改 → 再写
    a.load()
    a.state.stage = "S5"
    a.save(a.state)

    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["stage"] == "S5"
    assert on_disk["revision"] >= 3


# ---------------------------------------------------------------------- #
# revision 本身
# ---------------------------------------------------------------------- #
def test_revision_increments_monotonically(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    store = StateStore(path)
    store.load()
    seen = []
    for index in range(5):
        store.state.last_command = f"cmd-{index}"
        store.save(store.state)
        seen.append(json.loads(path.read_text(encoding="utf-8"))["revision"])
    assert seen == sorted(seen) and len(set(seen)) == 5


def test_force_skips_revision_check(tmp_path: Path) -> None:
    """`init --force` 重建状态时盘上已有 revision，仍须能写。"""
    path = tmp_path / "state.json"
    store = StateStore(path)
    store.load()
    store.save(store.state)

    rebuilt = StateStore(path)
    rebuilt.load()
    other = StateStore(path)
    other.load()
    other.save(other.state)  # 制造"盘上已更新"

    with pytest.raises(StateConflict):
        rebuilt.save(rebuilt.state)
    # force 走的是"重建"语义，不该被并发校验挡住
    rebuilt.save(rebuilt.state, force=True)
    assert json.loads(path.read_text(encoding="utf-8"))["revision"] >= 4


def test_concurrent_first_load_is_idempotent(tmp_path: Path) -> None:
    """两个进程同时首次 load：建空状态是幂等的，不该互报冲突。"""
    path = tmp_path / "state.json"
    results: list[State] = []
    errors: list[BaseException] = []

    def boot() -> None:
        try:
            results.append(StateStore(path).load())
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=boot) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not errors, errors
    assert len(results) == 4
    assert all(state.stage == "S0A" for state in results)


def test_v2_state_without_revision_reads_as_zero(tmp_path: Path) -> None:
    """老数据没有 revision 字段：读成 0，不该报错。"""
    path = tmp_path / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"schema_version": 2, "stage": "S3", "owner": "old", "artifacts": {}}),
        encoding="utf-8",
    )
    state = StateStore(path).load()
    assert state.revision == 0
    assert state.stage == "S3"


# ---------------------------------------------------------------------- #
# 损坏隔离的边界：内容坏 = 隔离；路径坏 = 报错
# ---------------------------------------------------------------------- #
def test_corrupt_content_is_quarantined(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{ 这不是 JSON", encoding="utf-8")
    store = StateStore(path)
    assert store.load().stage == "S0A"
    assert store.last_recovery is not None
    assert store.last_recovery.exists()


def test_directory_state_path_raises_instead_of_silently_resetting(tmp_path: Path) -> None:
    """`state.json` 变成目录时不能"隔离后当空状态"——那会让用户以为进度丢了。"""
    path = tmp_path / "state.json"
    path.mkdir(parents=True)
    with pytest.raises(OSError):
        StateStore(path).load()
    assert path.is_dir(), "现场必须原样保留"


@pytest.mark.skipif(os.name != "nt", reason="Windows 上 os.replace 期间读者会被拒；POSIX 不会")
def test_read_survives_transient_permission_error(tmp_path: Path, monkeypatch) -> None:
    """读侧必须扛住一次瞬时 PermissionError。

    这是概率性缺陷：多进程测试里大约几十次才撞一次（手测 6 进程 × 10 次撞到过，
    单测 4 × 10 三次都没撞到），所以这里用**确定性**方式复现一次——
    否则"读者重试"这行代码被删掉也不会有人发现。
    """
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"revision": 3, "stage": "S3"}), encoding="utf-8")
    real_read = Path.read_text
    state = {"calls": 0, "path": path}

    def flaky(self, *args, **kwargs):
        if state["calls"] == 0 and Path(self) == state["path"]:
            state["calls"] += 1
            raise PermissionError(13, "sharing violation")
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky)
    snapshot = FileBackend(path).read()
    assert state["calls"] == 1, "应恰好重试一次"
    assert snapshot.revision == 3


# ---------------------------------------------------------------------- #
# 抽象边界：换后端不改上层
# ---------------------------------------------------------------------- #
class _MemoryBackend:
    """最小内存实现，用来证明 `StateStore` 只依赖契约、不依赖文件。"""

    def __init__(self) -> None:
        self._payload: dict = {}
        self._revision = 0

    def read(self) -> StateSnapshot:
        return StateSnapshot(dict(self._payload), self._revision, bool(self._payload))

    def write(self, payload: dict, expected: int, *, force: bool = False) -> int:
        if not force and self._revision != int(expected):
            raise StateConflict("内存后端版本不一致", expected=self._revision, actual=int(expected))
        self._revision += 1
        self._payload = dict(payload)
        self._payload["revision"] = self._revision
        return self._revision


def test_backend_is_swappable(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "unused.json", backend=_MemoryBackend())
    store.load()
    store.state.stage = "S4"
    store.save(store.state)
    assert store.state.revision == 2
    assert not (tmp_path / "unused.json").exists(), "换后端后不应再碰文件"


# ---------------------------------------------------------------------- #
# 真多进程：40 次写，一次不丢
# ---------------------------------------------------------------------- #
_WRITER = """
import sys, time
from specflow.engine.state import StateStore
from specflow.errors import LockBusy, StateConflict

path, tag, rounds = sys.argv[1], sys.argv[2], int(sys.argv[3])
store = StateStore(path)
store.load()
for index in range(rounds):
    for _attempt in range(600):
        try:
            state = store.load()
            state.rounds[tag] = int(state.rounds.get(tag) or 0) + 1
            store.save(state)
            break
        except (StateConflict, LockBusy):
            time.sleep(0.002)
    else:
        print("STUCK", tag, index)
        sys.exit(3)
print("OK", tag)
"""


def test_multiprocess_writes_lose_nothing(tmp_path: Path) -> None:
    """4 个真实进程各写 10 次；盘上每个进程的计数都必须是 10。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    state_path = repo / "state.json"
    StateStore(state_path).load()

    env = hook_env(repo)
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", _WRITER, str(state_path), f"p{index}", "10"],
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        for index in range(4)
    ]
    outputs = []
    for proc in procs:
        stdout, stderr = proc.communicate(timeout=180)
        outputs.append((proc.returncode, stdout.strip(), stderr.strip()))

    assert all(code == 0 for code, _, _ in outputs), outputs
    final = json.loads(state_path.read_text(encoding="utf-8"))
    assert final["rounds"] == {f"p{index}": 10 for index in range(4)}, final["rounds"]


# ---------------------------------------------------------------------- #
# CLI 侧的语义
# ---------------------------------------------------------------------- #
def test_init_force_rebuild_succeeds_on_existing_repo(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert run_cli(repo, "init").returncode == 0
    first = json.loads((repo / ".spec" / "state.json").read_text(encoding="utf-8"))
    assert run_cli(repo, "init", "--force").returncode == 0
    second = json.loads((repo / ".spec" / "state.json").read_text(encoding="utf-8"))
    # 重建不重置代数：revision 单调，避免并发方手里的 expected 突然"又匹配上了"
    assert second["revision"] > first["revision"]


def test_state_conflict_is_gate_blocked_not_crash() -> None:
    """冲突是"规则拒绝当前这次操作"（2），不是"程序故障"（1）也不是"要人决策"（3）。"""
    assert issubclass(StateConflict, GateBlocked)
    assert StateConflict("x").exit_code == 2


# ---------------------------------------------------------------------- #
# 存储层收敛：自动写者不该靠"人重跑一次"
#
# CLI 冲突后重跑是人的动作；hook 没有人在替它重跑。没有存储层重试时，
# 「冲突被检出」在业务上就等于「这次计数真的丢了」——检测越准，丢得越准。
# ---------------------------------------------------------------------- #
class _FlakyBackend:
    """前 N 次写必冲突（模拟别人抢先写了一步），之后正常。"""

    def __init__(self, failures: int = 1) -> None:
        self.failures = failures
        self.writes = 0
        self._payload: dict = {}
        self._revision = 0

    def read(self) -> StateSnapshot:
        return StateSnapshot(dict(self._payload), self._revision, bool(self._payload))

    def write(self, payload: dict, expected: int, *, force: bool = False) -> int:
        self.writes += 1
        if self.writes <= self.failures:
            # 冲突的语义是"盘上已经前进了一步"：revision 必须真的变大，
            # 否则重试读回来仍是老版本，会陷入无意义的循环
            self._revision += 1
            self._payload = {"someone_else": True, "revision": self._revision}
            raise StateConflict("模拟抢先写", expected=self._revision, actual=int(expected))
        self._revision += 1
        self._payload = dict(payload)
        self._payload["revision"] = self._revision
        return self._revision


def test_mutation_retries_instead_of_throwing_at_caller(tmp_path: Path) -> None:
    backend = _FlakyBackend(failures=2)
    store = StateStore(tmp_path / "state.json", backend=backend)

    count = store.record_gate_failure("qa")

    assert count == 1, "重试后计数必须真的落盘，而不是把冲突甩给 hook"
    assert backend.writes == 3, "两次冲突 + 一次成功"


def test_mutation_gives_up_after_bounded_retries(tmp_path: Path) -> None:
    """重试必须是**有界**的：一直冲突说明有人长时间占着状态，该报错让人看。"""
    backend = _FlakyBackend(failures=99)
    store = StateStore(tmp_path / "state.json", backend=backend)
    store.load()  # 建库本身也是一次写，不计入本次尝试次数
    backend.writes = 0

    with pytest.raises(StateConflict):
        store.bump_round("S1")

    assert backend.writes == 1 + store.CONFLICT_RETRIES, "次数上限要能被断言，否则等于无限重试"


_GATE_BUMPER = """
import sys
from specflow.engine.state import StateStore

path, rounds = sys.argv[1], int(sys.argv[2])
store = StateStore(path)
for _ in range(rounds):
    store.record_gate_failure("qa")
print("OK")
"""


def test_multiprocess_gate_failures_converge(tmp_path: Path) -> None:
    """4 个进程各触发 5 次门控失败：盘上必须是 20，不能是"检出冲突但计数丢了"。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    state_path = repo / "state.json"
    StateStore(state_path).load()

    env = hook_env(repo)
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", _GATE_BUMPER, str(state_path), "5"],
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        for _ in range(4)
    ]
    outputs = [(proc.communicate(timeout=180), proc.returncode) for proc in procs]

    assert all(code == 0 for _, code in outputs), outputs
    final = json.loads(state_path.read_text(encoding="utf-8"))
    assert final["gate_failures"] == {"qa": 20}, final["gate_failures"]
