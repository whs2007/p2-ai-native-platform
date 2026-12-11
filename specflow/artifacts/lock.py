"""跨进程写锁：`.spec/locks/<artifact>.lock`（docs/07 §3.5 / §4.5、docs/04 §8）。

实现：`O_CREAT | O_EXCL` 原子创建。默认**失败不重试不等待**，直接 `LockBusy`
（退出码 3）——产物写锁是「有人正在写这份产物」的信号，等着不如让人看见。
状态写入（`engine/backend.py`）是内循环，传 `wait_s>0` 时才带退避重试。
TTL 120s；过期允许抢占，旧锁改名为 `<artifact>.lock.stale.<ts>` 留证。
只写者（CLI / runner）加锁，Hooks 只读不加锁。
"""

from __future__ import annotations

import json
import os
import random
import socket
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from specflow.errors import LockBusy
from specflow.util import atomic_write_text, now_iso, parse_iso

_O_BINARY = getattr(os, "O_BINARY", 0)


class FileLock:
    """单产物的跨进程写锁（上下文管理器）。"""

    def __init__(
        self,
        path: Path,
        artifact: str,
        owner: str,
        session_id: str,
        ttl_s: int = 120,
        wait_s: float = 0.0,
    ) -> None:
        self.path = Path(path)
        self.artifact = artifact
        self.owner = owner
        self.session_id = session_id
        self.ttl_s = max(1, int(ttl_s))
        #: 等锁上限（秒）。0 = 不等待，抢不到立刻 `LockBusy`（产物写锁的既有语义）。
        #: 状态写入传正数：它处在外层重试循环里，抢不到锁就报错会让并发退化成"全失败"。
        self.wait_s = max(0.0, float(wait_s))
        self._acquired = False
        self.info: dict[str, Any] | None = None

    # ------------------------------------------------------------------ #
    # 获取 / 续期 / 释放
    # ------------------------------------------------------------------ #
    def acquire(self) -> None:
        """抢锁；`wait_s>0` 时在期限内退避重试，超时仍抛 `LockBusy`。"""
        deadline = time.monotonic() + self.wait_s
        while True:
            try:
                self._acquire_once()
                return
            except LockBusy:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                # 抖动而非固定间隔：多个等待者同时醒来会反复撞车（CI 上真出现过）
                time.sleep(min(random.uniform(0.01, 0.05), remaining))

    def _acquire_once(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = self._new_payload()
        text = json.dumps(payload, ensure_ascii=False)
        for _attempt in range(3):
            try:
                handle = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _O_BINARY, 0o644)
            except (FileExistsError, PermissionError):
                # Windows 上「锁文件正在被持有者删除」时，O_EXCL 创建返回的是
                # ERROR_ACCESS_DENIED（PermissionError）而不是 ERROR_FILE_EXISTS，
                # 于是"抢锁"会抛出一个看起来像权限问题的异常把命令打崩。两种
                # 异常都按"锁可能已存在"处理，具体是哪种由下面重新读文件来判断。
                existing = self._read()
                if existing is None:
                    if not self.path.exists():
                        # 锁已被删除，只是窗口没关上：立刻重试创建，别报 busy
                        continue
                    # 锁文件在但读不出内容：持有者可能正夹在「O_EXCL 创建」
                    # 与「写入 payload」之间，也可能上次进程恰好死在中间。
                    # 不偷活人的锁——CI ubuntu 真出现过空锁被当过期抢走、
                    # 两个线程都拿到 ok 的情况。只有文件年龄超过 TTL
                    # （不可能是正在写入的活锁）才按崩溃孤儿回收留证。
                    if self._age_seconds() > self.ttl_s:
                        self._steal()
                        continue
                    raise LockBusy(
                        f"{self.artifact} 写锁存在但内容不可读（持有者可能正在写入）；"
                        f"如确认无主可用 specflow unlock {Path(self.artifact).stem} --force"
                    ) from None
                remaining = self._remaining_seconds(existing)
                if remaining > 0:
                    raise LockBusy(self._busy_message(existing, remaining)) from None
                self._steal()
                continue
            try:
                os.write(handle, text.encode("utf-8"))
            finally:
                os.close(handle)
            self._acquired = True
            self.info = payload
            return
        raise LockBusy(
            f"{self.artifact} 写锁竞争失败（已被其它会话抢占），请稍后重试或 "
            f"specflow unlock {Path(self.artifact).stem} --force"
        )

    def renew(self) -> None:
        """续期：重写 `expire_at`（长阶段每 30s 调一次）。"""
        existing = self._read()
        if existing is None:
            raise LockBusy(f"{self.artifact} 写锁已丢失（无法续期），请重新获取或 specflow unlock 后重试")
        payload = dict(existing)
        payload["expire_at"] = self._expire_at()
        atomic_write_text(self.path, json.dumps(payload, ensure_ascii=False))
        self.info = payload

    def release(self) -> None:
        """释放；锁不存在不报错（`finally` 里安全调用）。

        **必须重试**：Windows 上别的进程恰好正在 `read_text` 这个锁文件时，
        `unlink` 会抛 `PermissionError`。原实现把这个异常吞掉直接返回，锁文件于是
        残留到 TTL 到期——高频并发下表现为别人干等一整个 TTL 再抢，看起来像死锁
        （实测 4 进程 × 10 次写会卡到 180s 超时）。

        重试仍失败时**留事件**：锁没删掉会拖慢后来者，这种"看起来释放了、其实没释放"
        必须能被看见，不能悄悄算了。
        """
        self._acquired = False
        for attempt in range(20):
            try:
                self.path.unlink()
                return
            except FileNotFoundError:
                return
            except OSError:
                if attempt == 19:
                    from specflow.observability import log_event

                    log_event(
                        "lock.release_failed",
                        level="warning",
                        artifact=self.artifact,
                        path=str(self.path),
                        detail="锁文件未能删除，将在 TTL 到期后被下一个写者回收",
                    )
                    return
                time.sleep(0.005)

    @property
    def acquired(self) -> bool:
        return self._acquired

    def __enter__(self) -> FileLock:
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()

    # ------------------------------------------------------------------ #
    # 内部
    # ------------------------------------------------------------------ #
    def _new_payload(self) -> dict[str, Any]:
        return {
            "artifact": self.artifact,
            "pid": os.getpid(),
            "owner": self.owner,
            "session_id": self.session_id,
            "host": socket.gethostname(),
            "acquired_at": now_iso(),
            "expire_at": self._expire_at(),
        }

    def _expire_at(self) -> str:
        return (datetime.now().astimezone() + timedelta(seconds=self.ttl_s)).isoformat(timespec="seconds")

    def _read(self) -> dict[str, Any] | None:
        try:
            raw = self.path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (FileNotFoundError, json.JSONDecodeError, OSError, UnicodeDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def _remaining_seconds(self, info: dict[str, Any] | None) -> int:
        if not info:
            return 0
        expire_at = info.get("expire_at")
        if not expire_at:
            return 0
        try:
            expire = parse_iso(str(expire_at))
        except (TypeError, ValueError):
            return 0
        if expire.tzinfo is None:
            expire = expire.astimezone()
        remaining = (expire - datetime.now().astimezone()).total_seconds()
        return max(0, int(remaining))

    def _age_seconds(self) -> float:
        """锁文件的年龄（现在 - mtime）；读不出 mtime 一律按 0（保守 busy）。"""
        try:
            return max(0.0, time.time() - self.path.stat().st_mtime)
        except OSError:
            return 0.0

    def _busy_message(self, info: dict[str, Any] | None, remaining: int) -> str:
        info = info or {}
        owner = info.get("owner") or "?"
        pid = info.get("pid") or "?"
        session = info.get("session_id") or "ses_unknown"
        return (
            f"{self.artifact} 正被 {session} 写入（owner={owner}，pid={pid}，剩余 {remaining}s），"
            f"请稍后重试或 specflow unlock {Path(self.artifact).stem} --force"
        )

    def _steal(self) -> None:
        """TTL 过期：把旧锁改名留证，随后重新尝试创建。"""
        stale = self.path.with_name(f"{self.path.name}.stale.{int(time.time())}")
        try:
            os.replace(self.path, stale)
        except FileNotFoundError:
            return
        except OSError:
            return
