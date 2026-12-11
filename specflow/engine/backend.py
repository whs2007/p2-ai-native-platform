"""状态存储后端：把「读-比-写」收成一次原子操作（M1 · 生产就绪批次 E 第一刀）。

## 这个模块解决什么

`state.json` 的写入一直是 `load() → 改内存 → dump_json()`。`dump_json` 用
「临时文件 + `os.replace`」保证**不会读到半截文件**，于是很容易得出"已经安全"的
结论。但原子替换只保证单次写的完整性，**完全不防丢更新**：

```
进程 A: load(rev=5) ──┐
进程 B: load(rev=5) ──┼─→ A.save()  # 盘上 rev=6，含 A 的修改
                      └─→ B.save()  # 盘上 rev=6，含 B 的修改，A 的修改消失
```

两个进程都"成功"了，日志都干净，只有一份改动凭空不见。触发场景不罕见：CI 并行
job、`watch` 与手动命令同时跑、hook 与 CLI 撞在同一秒。这类故障**没有任何报错**，
只在事后发现"产物登记丢了 / 门控状态回退了"。

## 做法

`FileBackend.write()` 在**跨进程锁内**重读盘上 revision，与调用方手里的
`expected` 比对，不一致就抛 `StateConflict`；一致才写，并把 revision +1。

- 比较发生在锁内 → 没有 TOCTOU 窗口（"先 stat 再写"的朴素做法有）；
- 锁用既有的 `FileLock`（O_EXCL + TTL + 过期留证），只是带 `wait_s` 退避；
- revision 存进 `state.json` 自身 → 不需要旁路元数据文件，备份/恢复天然一致。

## 边界（必须说清，否则会被当成分布式锁）

- 锁是**本机文件锁**，跨机器无效。多人协作仍靠 Git，冲突仍靠人裁决；
- 因此这里给的是"**同一台机器上多个进程不互相覆盖**"，不是"多人协同编辑"；
- 真正的多机并发需要状态外置（SQL/对象存储），那时换掉 `StateBackend` 实现即可，
  上层 `StateStore` 与所有调用点不用改——这正是本模块把边界画在这里的原因。
"""

from __future__ import annotations

import json
import os
import socket
import threading
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from specflow.artifacts.lock import FileLock
from specflow.errors import LockBusy, StateConflict
from specflow.util import atomic_write_text, now_iso, read_text_retry

__all__ = ["FileBackend", "StateBackend", "StateSnapshot"]

#: 状态版本字段（与 `migrations.SCHEMA_KEY` 同名，此处单独定义避免循环导入）
_REVISION_KEY = "revision"

# ---------------------------------------------------------------------- #
# 进程内互斥表
#
# 为什么光有文件锁不够：`FileLock` 基于 `O_CREAT|O_EXCL`，它区分的是「有没有
# 别的写者」，但**不区分写者在同进程还是别的进程**。同一进程的两个线程争同一把
# 文件锁时，胜者持锁、败者退避；一旦胜者的 `release()` 在 Windows 上撞上
# 「文件被占」而失败（`OSError` 被吞掉），锁文件就残留到 TTL 到期——实测表现为
# 其他线程干等 8 秒后 `LockBusy`，明明只该等几毫秒。
#
# 因此分两层：**同进程用线程锁，跨进程用文件锁**。两层顺序固定（先线程后文件），
# 不会互相等待成环。
# ---------------------------------------------------------------------- #
_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.Lock] = {}


def _thread_lock(key: str) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
        return lock


class StateSnapshot:
    """一次读取的结果：`payload`（原始 dict）+ `revision`（CAS 比较值）。"""

    __slots__ = ("payload", "revision", "exists")

    def __init__(self, payload: dict[str, Any], revision: int, exists: bool) -> None:
        self.payload = payload
        self.revision = revision
        self.exists = exists

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"StateSnapshot(revision={self.revision}, exists={self.exists})"


@runtime_checkable
class StateBackend(Protocol):
    """状态存储的最小契约。

    只有两个方法，这是刻意的：任何更细的接口（`update_field` 之类）都会把
    "状态语义"漏进存储层，换实现时就得重写一遍语义。这里只管**字节与版本**。
    """

    def read(self) -> StateSnapshot:
        """读取当前状态（含 revision）；不存在时返回空 payload + revision 0。"""

    def write(self, payload: dict[str, Any], expected: int, *, force: bool = False) -> int:
        """CAS 写入；返回新 revision。`expected` 与盘上不符时抛 `StateConflict`。"""


class FileBackend:
    """`.spec/state.json` 的文件实现（本机多进程安全）。"""

    def __init__(
        self,
        path: Path,
        *,
        lock_path: Path | None = None,
        wait_s: float = 8.0,
        #: 状态锁 TTL 刻意短于产物锁（120s）：状态写入是毫秒级事务，崩了也不该
        #: 让全组等两分钟；残留锁 10s 后被下一个写者回收，代价可控。
        ttl_s: int = 10,
    ) -> None:
        self.path = Path(path)
        #: 默认锁放在状态文件旁边：`<spec>/locks/state.lock`
        self.lock_path = Path(lock_path) if lock_path else self.path.parent / "locks" / "state.lock"
        self.wait_s = max(0.0, float(wait_s))
        self.ttl_s = max(1, int(ttl_s))

    # ------------------------------------------------------------------ #
    # 读
    # ------------------------------------------------------------------ #
    def read(self) -> StateSnapshot:
        """读盘。不加锁：`os.replace` 保证读到的要么是旧版要么是新版，不会是半截。

        **只把"文件不存在"当空状态**，其余 OSError 一律上抛。理由：`state.json`
        变成一个目录、权限被改、盘掉线，都不是"数据损坏"，把它们悄悄当成空状态
        会让用户以为进度丢了并重建——真正该做的是报错让人来看现场。
        """
        try:
            raw = read_text_retry(self.path)
        except FileNotFoundError:
            return StateSnapshot({}, 0, False)
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            raise
        if not isinstance(payload, dict):
            raise ValueError(f"{self.path} 顶层应为对象，实际为 {type(payload).__name__}")
        return StateSnapshot(payload, _revision_of(payload), True)

    # ------------------------------------------------------------------ #
    # 写（锁内 CAS）
    # ------------------------------------------------------------------ #
    def write(self, payload: dict[str, Any], expected: int, *, force: bool = False) -> int:
        deadline = self.wait_s
        tlock = _thread_lock(str(self.lock_path.resolve()))
        if not tlock.acquire(timeout=max(0.001, deadline)):
            raise LockBusy(
                f"state 写锁在 {deadline:.0f}s 内未被同进程其它线程释放；"
                "若有线程卡在写盘，请检查磁盘或缩短单次写的事务范围。"
            )
        try:
            lock = FileLock(
                self.lock_path,
                artifact="state",
                owner="specflow",
                session_id=f"pid{os.getpid()}@{socket.gethostname()}",
                ttl_s=self.ttl_s,
                wait_s=self.wait_s,
            )
            with lock:
                # 锁内重读：这才是 compare 的起点。锁外读到的 revision 已经过期了。
                current = self.read()
                if not force and current.revision != int(expected):
                    raise StateConflict(
                        f".spec/state.json 已被其它进程修改（盘上 rev={current.revision}，"
                        f"本次基于 rev={int(expected)}），写入已放弃以免覆盖对方的改动。",
                        expected=current.revision,
                        actual=int(expected),
                        payload=current.payload,
                    )
                new_revision = current.revision + 1
                body = dict(payload)
                body[_REVISION_KEY] = new_revision
                body.setdefault("updated_at", now_iso())
                # 原子替换：先写临时文件再 replace，崩溃不会留下半截 JSON
                atomic_write_text(self.path, json.dumps(body, ensure_ascii=False, indent=2) + "\n")
                return new_revision
        finally:
            tlock.release()


def _revision_of(payload: dict[str, Any]) -> int:
    """从 payload 取 revision；缺失/非法一律 0（老数据没有这个字段）。"""
    try:
        return max(0, int(payload.get(_REVISION_KEY) or 0))
    except (TypeError, ValueError):
        return 0
