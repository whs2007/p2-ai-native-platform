"""CI 作业状态机：显式迁移、取消、超时、重放、完整历史。

v2.0 的 pipeline 直接把终态写进 `job.json`，无法表达"排队中/已取消/已超时/重放自哪次"。
v3.0 用 `JobStore` 管理状态，每次迁移校验合法性并落盘 history；`job.json`
保留原有全部键（额外追加状态字段），因此 QA 与既有 e2e 不受影响。

工程化加固（审计 P2）：
- 线程锁之外增加 O_EXCL 跨进程文件锁，CI 多进程并发不会丢更新；
- `replay()` 默认禁止重放 passed 作业，避免重复触发发布；
- `job_id` 校验防路径穿越；状态文件在 POSIX 上收紧到 0600；
- `IllegalJobTransition` 纳入 SpecflowError 体系，CLI 统一处理退出码。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from specflow.errors import SpecflowError
from specflow.util import atomic_write_text, now_iso

log = logging.getLogger(__name__)


def _emit_safely(audit: Any, **kwargs: Any) -> None:
    """写作业审计；失败只告警，不把「已完成的迁移」报成失败。

    状态迁移在拿到文件锁后已经落盘，此时抛异常会让调用方以为迁移没发生，
    重试又会撞上 IllegalJobTransition——比丢一条审计更糟。所以这里降级为告警 + 日志。
    """
    if audit is None:
        return
    try:
        audit.emit(**kwargs)
    except SpecflowError as exc:
        log.error("作业审计写入失败（状态已变更，审计缺失）：%s", exc)


__all__ = ["TERMINAL_STATES", "TRANSITIONS", "IllegalJobTransition", "JobRecord", "JobStore"]

QUEUED = "queued"
RUNNING = "running"
PASSED = "passed"
FAILED = "failed"
CANCELLED = "cancelled"
TIMED_OUT = "timed_out"

TERMINAL_STATES = frozenset({PASSED, FAILED, CANCELLED, TIMED_OUT})
TRANSITIONS: dict[str, frozenset[str]] = {
    QUEUED: frozenset({RUNNING, CANCELLED}),
    RUNNING: frozenset({PASSED, FAILED, CANCELLED, TIMED_OUT}),
    PASSED: frozenset(),
    FAILED: frozenset(),
    CANCELLED: frozenset(),
    TIMED_OUT: frozenset(),
}


class IllegalJobTransition(SpecflowError):
    """作业状态机非法迁移（CLI 统一按退出码 1 处理）。"""


class _FileMutex:
    """O_EXCL 跨进程互斥；线程锁只能保护进程内，CI 多进程时会丢更新。"""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.path = self.root / ".jobs.lock"

    def _stale(self) -> bool:
        try:
            info = json.loads(self.path.read_text(encoding="utf-8"))
            if time.time() - float(info.get("ts") or 0) > 5.0:
                return True
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        try:
            return time.time() - self.path.stat().st_mtime > 5.0
        except OSError:
            return False

    def __enter__(self) -> _FileMutex:
        self.root.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + 5.0
        while True:
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    os.write(fd, json.dumps({"pid": os.getpid(), "ts": time.time()}).encode())
                finally:
                    os.close(fd)
                return self
            except FileExistsError:
                if self._stale():
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
                    continue
                if time.monotonic() > deadline:
                    raise IllegalJobTransition("作业状态文件锁竞争超时，请稍后重试") from None
                time.sleep(0.01)
            except OSError as exc:
                raise IllegalJobTransition(f"无法获取作业状态锁：{exc}") from exc

    def __exit__(self, *_args: Any) -> None:
        try:
            self.path.unlink()
        except OSError:
            pass


@dataclass
class JobRecord:
    job_id: str
    run_id: str
    state: str = QUEUED
    attempt: int = 1
    created_at: str = ""
    updated_at: str = ""
    timeout_s: float = 0.0
    correlation_id: str = ""
    replay_of: str = ""
    reason: str = ""
    history: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL_STATES


class JobStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self._lock = threading.Lock()
        self._mutex = _FileMutex(self.root)

    def _path(self, job_id: str) -> Path:
        # job_id 由 create() 生成（JOB- + hex）；外部传入时防止路径穿越。
        if not job_id or not job_id.replace("-", "").isalnum():
            raise IllegalJobTransition(f"非法作业 id：{job_id!r}")
        return self.root / f"{job_id}.json"

    def _save(self, record: JobRecord) -> None:
        path = self._path(record.job_id)
        atomic_write_text(path, json.dumps(record.as_dict(), ensure_ascii=False, indent=2) + "\n")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def _load(self, job_id: str) -> JobRecord:
        path = self._path(job_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise KeyError(f"作业不存在：{job_id}") from exc
        return JobRecord(
            **{key: value for key, value in data.items() if key in JobRecord.__dataclass_fields__}
        )

    def create(
        self,
        run_id: str,
        *,
        timeout_s: float = 0.0,
        correlation_id: str = "",
        attempt: int = 1,
        replay_of: str = "",
    ) -> JobRecord:
        stamp = now_iso()
        record = JobRecord(
            job_id="JOB-" + uuid.uuid4().hex[:12].upper(),
            run_id=str(run_id),
            state=QUEUED,
            attempt=int(attempt),
            created_at=stamp,
            updated_at=stamp,
            timeout_s=float(timeout_s),
            correlation_id=str(correlation_id or ""),
            replay_of=str(replay_of or ""),
            history=[{"from": "", "to": QUEUED, "at": stamp, "by": "system"}],
        )
        with self._lock, self._mutex:
            self._save(record)
        return record

    def get(self, job_id: str) -> JobRecord:
        return self._load(job_id)

    def transition(
        self,
        job_id: str,
        to: str,
        *,
        by: str = "system",
        reason: str = "",
        audit: Any = None,
    ) -> JobRecord:
        with self._lock, self._mutex:
            record = self._load(job_id)
            allowed = TRANSITIONS.get(record.state, frozenset())
            if to not in allowed:
                raise IllegalJobTransition(
                    f"非法作业迁移：{record.state} → {to}（允许：{sorted(allowed) or '无，已是终态'}）"
                )
            previous = record.state
            record.state = to
            record.updated_at = now_iso()
            record.reason = str(reason or "")
            record.history.append({"from": previous, "to": to, "at": record.updated_at, "by": by})
            self._save(record)
        if audit is not None:
            _emit_safely(
                audit,
                action="job.transition",
                outcome="ok" if to != FAILED else "error",
                actor=by,
                resource=record.run_id,
                detail={"job_id": job_id, "from": previous, "to": to, "attempt": record.attempt},
                correlation_id=record.correlation_id,
            )
        return record

    def cancel(self, job_id: str, *, by: str = "", reason: str = "", audit: Any = None) -> JobRecord:
        return self.transition(job_id, CANCELLED, by=by, reason=reason or "人工取消", audit=audit)

    def check_timeout(
        self,
        job_id: str,
        *,
        now: float | None = None,
        audit: Any = None,
    ) -> JobRecord:
        """running 且已超时 → timed_out；其它状态原样返回。"""
        record = self._load(job_id)
        if record.state != RUNNING or record.timeout_s <= 0:
            return record
        started = next(
            (item["at"] for item in reversed(record.history) if item.get("to") == RUNNING),
            record.created_at,
        )
        try:
            elapsed = (now if now is not None else time.time()) - _epoch_from(record, started)
        except (TypeError, ValueError):
            return record
        if elapsed > record.timeout_s:
            return self.transition(
                job_id, TIMED_OUT, by="watchdog", reason=f"超过 {record.timeout_s}s", audit=audit
            )
        return record

    def replay(
        self,
        job_id: str,
        *,
        correlation_id: str = "",
        audit: Any = None,
        force: bool = False,
    ) -> JobRecord:
        """终态作业可重放：生成新 attempt，保留血缘，不修改原记录。

        通过的作业默认禁止重放（避免重复触发发布）；确需重放须显式 `force=True`。
        重放只新建记录、不改原记录，因此无需额外持有外层文件锁。
        """
        original = self._load(job_id)
        if not original.terminal:
            raise IllegalJobTransition(f"作业 {job_id} 仍在 {original.state}，不能重放")
        if original.state == PASSED and not force:
            raise IllegalJobTransition(
                f"作业 {job_id} 已通过，默认禁止重放（避免重复发布）；确需重放请显式 force=True"
            )
        created = self.create(
            original.run_id,
            timeout_s=original.timeout_s,
            correlation_id=correlation_id or original.correlation_id,
            attempt=original.attempt + 1,
            replay_of=original.job_id,
        )
        if audit is not None:
            _emit_safely(
                audit,
                action="job.replay",
                resource=original.run_id,
                detail={"source_job_id": original.job_id, "new_job_id": created.job_id},
                correlation_id=created.correlation_id,
            )
        return created

    def list(self) -> list[JobRecord]:
        if not self.root.is_dir():
            return []
        records: list[JobRecord] = []
        for path in sorted(self.root.glob("JOB-*.json")):
            try:
                records.append(self._load(path.stem))
            except (KeyError, IllegalJobTransition):
                continue
        return records

    def snapshot(self) -> dict[str, Any]:
        records = self.list()
        by_state: dict[str, int] = {}
        for record in records:
            by_state[record.state] = by_state.get(record.state, 0) + 1
        return {"total": len(records), "by_state": by_state, "root": str(self.root)}


def _epoch_from(record: JobRecord, stamp: str) -> float:
    """把 ISO 时间戳换算成 epoch 秒；无法解析时返回当前时间（不误判超时）。"""
    from datetime import datetime

    del record  # 保留参数以兼容旧调用签名
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except (TypeError, ValueError):
        return time.time()
