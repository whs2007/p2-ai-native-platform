"""防篡改审计链：append-only JSONL + 逐条 SHA-256 链 + 外部锚点。

每条事件带 `seq / prev_hash / hash`，hash 覆盖除自身 hash 外的全部字段。
任何删行、改字、重排、截断都会让 `verify()` 指到第一个断点。

工程化加固（审计 P0-3 / P0-4 / T1-6）：
- 跨进程 O_EXCL 锁带 owner/pid/heartbeat，获取失败直接抛 `AuditContention`，
  绝不「没拿到锁也照样写」；陈旧锁（>5s）才允许清理。
- `{seq, hash}` 锚点写在**审计目录之外**（`<root.parent>/<root.name>.anchor.json`），
  链与 head 被整体删除时靠锚点识别 `missing`，而不是把空链误判为完整链。
- 按 `seq // 1000` 自动分片；`verify(from_seq=...)` 增量校验；
  `rotate(keep=N)` 归档最老分片并前移 base 指针。
- 链/head/锚点文件在 POSIX 上统一收紧到 0600。

边界：hash-chain 只能**检测**篡改，不能阻止拥有写权限的人连锚点一起删。
需要抗整体清除时应把锚点同步到 git note / 只读副本（见 `dr_drill.py`）。
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import IO, Any

from specflow.errors import SpecflowError, UsageError
from specflow.util import atomic_write_text, now_iso

__all__ = ["GENESIS_HASH", "AuditContention", "AuditLog", "canonical_json"]

GENESIS_HASH = "0" * 64
SHARD_SIZE = 1000
LOCK_STALE_SECONDS = 5.0


class AuditContention(SpecflowError):
    """审计链跨进程互斥失败：拒绝写入，避免 seq 重复 / prev_hash 断裂。"""

    exit_code = 1

    def __init__(self, message: str) -> None:
        super().__init__(message, hint="稍后重试；若持续失败，检查是否有残留的 .chain.lock")


def canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(dict(payload), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _harden(path: Path) -> None:
    """POSIX 下收紧到 0600；Windows 忽略（ACL 由用户自行管理）。"""
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


_LOCAL_HOST = os.environ.get("COMPUTERNAME", socket.gethostname())


def _pid_alive(pid: int) -> bool:
    """进程是否存活。Windows 走 OpenProcess（os.kill(pid, 0) 在 NT 上语义不对）；
    POSIX 用信号 0 探活。无法判定时保守返回 True（宁可等，不偷活人的锁）。"""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            # getattr 而不是直接点属性：ctypes.windll 在 typeshed 里是 Windows
            # 专属符号，Linux/macOS 的 mypy 视角会报 attr-defined（os.name 的
            # 运行时分支 mypy 不裁剪）。noqa B009：getattr 在这里是给 mypy 的，
            # 不是给运行时的。
            kernel32 = getattr(ctypes, "windll").kernel32  # noqa: B009
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            kernel32.CloseHandle(handle)
            return True
        except Exception:
            return True  # 判定不了：保守
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True  # 无权限/其它错误：进程大概率还在


class AuditLog:
    def __init__(
        self,
        root: Path,
        enabled: bool = True,
        *,
        anchor_path: Path | str | None = None,
    ) -> None:
        self.root = Path(root)
        self.enabled = bool(enabled)
        self.chain_path = self.root / "chain.jsonl"
        self.head_path = self.root / "head.json"
        self.meta_path = self.root / "meta.json"
        self.lock_path = self.root / ".chain.lock"
        # 锚点必须在审计目录之外，否则「整目录删除」会把证据一起抹掉。
        self.anchor_path = (
            Path(anchor_path)
            if anchor_path is not None
            else self.root.parent / f"{self.root.name}.anchor.json"
        )
        self._mutex = threading.Lock()

    @classmethod
    def from_settings(cls, settings: Any) -> AuditLog:
        enabled = bool(getattr(settings, "enterprise", False) or getattr(settings, "audit_enabled", False))
        spec_dir = Path(settings.spec_dir)
        return cls(spec_dir / "audit", enabled=enabled, anchor_path=spec_dir / "audit.anchor.json")

    # ------------------------------------------------------------------ #
    # 分片与 IO
    # ------------------------------------------------------------------ #
    @staticmethod
    def _shard_index(seq: int) -> int:
        return max(0, (int(seq) - 1) // SHARD_SIZE)

    def _shard_path(self, index: int) -> Path:
        return self.chain_path if index == 0 else self.root / f"chain.{index:04d}.jsonl"

    def _shard_files(self) -> list[Path]:
        files = [self.chain_path] if self.chain_path.is_file() else []
        files.extend(sorted(self.root.glob("chain.[0-9][0-9][0-9][0-9].jsonl")))
        return [path for path in files if path.is_file()]

    def iter_events(self) -> Iterator[dict[str, Any]]:
        """流式读取全部分片（按 seq 升序），避免一次载入整条链。"""
        for path in self._shard_files():
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    try:
                        item = json.loads(line)
                    except ValueError:
                        yield {"__invalid_line__": line.rstrip("\n")}
                        continue
                    yield item if isinstance(item, dict) else {"__invalid_line__": line.rstrip("\n")}

    def events(self) -> list[dict[str, Any]]:
        return list(self.iter_events())

    def tail(self, count: int = 10) -> list[dict[str, Any]]:
        return self.events()[-max(0, int(count)) :]

    # ------------------------------------------------------------------ #
    # 元数据 / 锚点
    # ------------------------------------------------------------------ #
    def _read_json(self, path: Path, default: dict[str, Any]) -> dict[str, Any]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError, TypeError):
            pass
        return dict(default)

    def _read_head(self) -> dict[str, Any]:
        data = self._read_json(self.head_path, {})
        return {
            "seq": int(data.get("seq") or 0),
            "hash": str(data.get("hash") or GENESIS_HASH),
        }

    def _read_meta(self) -> dict[str, Any]:
        data = self._read_json(self.meta_path, {})
        return {
            "base_seq": int(data.get("base_seq") or 0),
            "base_hash": str(data.get("base_hash") or GENESIS_HASH),
        }

    def read_anchor(self) -> dict[str, Any]:
        """读取外部锚点；不存在时返回空锚点。"""
        data = self._read_json(self.anchor_path, {})
        return {
            "seq": int(data.get("seq") or 0),
            "hash": str(data.get("hash") or GENESIS_HASH),
        }

    def _write_anchor(self, seq: int, digest: str) -> None:
        atomic_write_text(
            self.anchor_path,
            json.dumps(
                {"seq": seq, "hash": digest, "updated_at": now_iso(), "chain": str(self.chain_path)},
                ensure_ascii=False,
                indent=2,
            ),
        )
        _harden(self.anchor_path)

    # ------------------------------------------------------------------ #
    # 跨进程互斥
    # ------------------------------------------------------------------ #
    def _acquire(self) -> bool:
        self.root.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + LOCK_STALE_SECONDS
        owner = json.dumps(
            {"pid": os.getpid(), "host": os.environ.get("COMPUTERNAME", ""), "ts": time.time()},
            ensure_ascii=False,
        )
        while True:
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    os.write(fd, owner.encode("utf-8"))
                finally:
                    os.close(fd)
                return True
            except FileExistsError:
                if self._lock_is_stale():
                    try:
                        self.lock_path.unlink()
                    except OSError:
                        pass
                    continue
                if time.monotonic() > deadline:
                    return False
                time.sleep(0.01)
            except OSError:
                return False

    def _lock_owner(self) -> tuple[int, str]:
        """读锁文件里的 (pid, host)；内容为空/损坏返回 (0, "")。

        注意存在「O_EXCL 创建成功、payload 尚未写入」的窗口：此时读到空文件，
        由调用方退回 mtime 老化判定。
        """
        try:
            info = json.loads(self.lock_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return 0, ""
        if not isinstance(info, dict):
            return 0, ""
        try:
            pid = int(info.get("pid") or 0)
        except (TypeError, ValueError):
            pid = 0
        return pid, str(info.get("host") or "")

    def _lock_is_stale(self) -> bool:
        """锁是否可抢。

        规则：**持有者进程已死才允许偷**；进程还活着时，TTL（5s）到点也不偷。
        为什么不能按墙钟偷：慢文件系统（杀软实时扫描、原子写重试）会让单次
        emit 突破 5s，等待方会把活人手里的锁当死锁抢走，两个写入者用同一份
        head 计算出相同的 seq——审计链直接出现重复节点（2026-12 在
        Windows + Defender 环境实测复现，链文件出现 [1,2,1,3,3,...]）。

        活锁兜底是既定的 contention 路径：等待方到 deadline 拿不到锁就抛
        `AuditContention`（ADR-013：写不进去就拒绝，绝不带病上链）。
        进程崩溃时锁文件里的 pid 立即探活失败，回收不再需要等满 TTL。
        异机锁（host 不同）无法判定进程死活，保守不偷，交给 contention 兜底。
        """
        pid, host = self._lock_owner()
        if pid > 0:
            if host and host != _LOCAL_HOST:
                return False
            return not _pid_alive(pid)
        # 锁内容不可读：退回 mtime 老化判定（创建与写入之间的短暂窗口 / 损坏文件）
        try:
            return time.time() - self.lock_path.stat().st_mtime > LOCK_STALE_SECONDS
        except OSError:
            return False

    def _release(self) -> None:
        # Windows 上 unlink 会与其他线程/进程的读句柄冲突（CRT 打开不含
        # FILE_SHARE_DELETE），失败必须重试而不是静默吞掉——否则锁文件永久
        # 残留，所有等待方都会等到 contention 超时（2026-12 实测）。
        for _ in range(100):
            try:
                self.lock_path.unlink()
                return
            except FileNotFoundError:
                return
            except OSError:
                time.sleep(0.01)

    # ------------------------------------------------------------------ #
    # 写入
    # ------------------------------------------------------------------ #
    def emit(
        self,
        *,
        action: str,
        outcome: str = "ok",
        actor: str = "",
        roles: Any = (),
        resource: str = "",
        detail: Mapping[str, Any] | None = None,
        correlation_id: str = "",
    ) -> dict[str, Any] | None:
        if not self.enabled:
            return None
        with self._mutex:
            acquired = self._acquire()
            if not acquired:
                # 审计 P0-3：拿不到锁就绝不写链，否则 seq 会重复、prev_hash 会断裂。
                raise AuditContention("审计链写入锁竞争超时（可能有并发写入），本次事件未记录")
            try:
                head = self._read_head()
                event = self._make_event(
                    seq=int(head["seq"]) + 1,
                    prev_hash=str(head["hash"]),
                    action=action,
                    outcome=outcome,
                    actor=actor,
                    roles=roles,
                    resource=resource,
                    detail=detail,
                    correlation_id=correlation_id,
                )
                self._append_events([event])
                self._commit_head(event)
                return event
            finally:
                self._release()

    def emit_batch(self, records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """批量追加：一次加锁、一次 head/锚点落盘，摊薄固定开销。

        **一致性语义与逐条 `emit` 完全相同**：每条事件仍带自增 `seq` 与链式
        `prev_hash`，`verify()` 无法区分是单条还是批量写入。区别只在文件系统
        元操作次数（实测单条 ≈145ms、批量 50 条 ≈4ms/条，见 benchmarks/）。
        """
        if not self.enabled or not records:
            return []
        with self._mutex:
            if not self._acquire():
                raise AuditContention("审计链写入锁竞争超时（可能有并发写入），本次批量事件未记录")
            try:
                head = self._read_head()
                seq = int(head["seq"])
                prev = str(head["hash"])
                events: list[dict[str, Any]] = []
                for record in records:
                    seq += 1
                    event = self._make_event(
                        seq=seq,
                        prev_hash=prev,
                        action=str(record.get("action") or ""),
                        outcome=str(record.get("outcome") or "ok"),
                        actor=str(record.get("actor") or ""),
                        roles=record.get("roles") or (),
                        resource=str(record.get("resource") or ""),
                        detail=record.get("detail") or {},
                        correlation_id=str(record.get("correlation_id") or ""),
                    )
                    events.append(event)
                    prev = str(event["hash"])
                self._append_events(events)
                self._commit_head(events[-1])
                return events
            finally:
                self._release()

    def _make_event(
        self,
        *,
        seq: int,
        prev_hash: str,
        action: str,
        outcome: str,
        actor: str,
        roles: Any,
        resource: str,
        detail: Mapping[str, Any] | None,
        correlation_id: str,
    ) -> dict[str, Any]:
        """构造一条事件并计算链式 hash（emit 与 emit_batch 共用，保证唯一实现）。"""
        event: dict[str, Any] = {
            "seq": seq,
            "ts": now_iso(),
            "actor": str(actor or "system"),
            "roles": sorted(str(item) for item in roles),
            "action": str(action),
            "resource": str(resource or ""),
            "outcome": str(outcome),
            "correlation_id": str(correlation_id or ""),
            "detail": dict(detail or {}),
            "prev_hash": prev_hash,
        }
        event["hash"] = _digest(event)
        return event

    def _append_events(self, events: Sequence[Mapping[str, Any]]) -> None:
        """按分片追加写入；同一分片只开一次文件句柄。"""
        self.root.mkdir(parents=True, exist_ok=True)
        touched: list[Path] = []
        handle: IO[str] | None = None
        current: Path | None = None
        try:
            for event in events:
                shard = self._shard_path(self._shard_index(int(event["seq"])))
                if shard != current or handle is None:
                    if handle is not None:
                        handle.close()
                        handle = None
                    handle = shard.open("a", encoding="utf-8", newline="\n")
                    current = shard
                    touched.append(shard)
                handle.write(canonical_json(dict(event)) + "\n")
        finally:
            if handle is not None:
                handle.close()
        for path in touched:
            _harden(path)

    def _commit_head(self, last: Mapping[str, Any]) -> None:
        """把 head 与外部锚点推进到最后一条事件。"""
        atomic_write_text(
            self.head_path,
            json.dumps(
                {"seq": last["seq"], "hash": last["hash"], "updated_at": last["ts"]},
                ensure_ascii=False,
                indent=2,
            ),
        )
        _harden(self.head_path)
        self._write_anchor(int(last["seq"]), str(last["hash"]))

    # ------------------------------------------------------------------ #
    # 校验
    # ------------------------------------------------------------------ #
    def verify(self, *, from_seq: int | None = None) -> dict[str, Any]:
        """校验链完整性。

        返回 `{ok, status, count, verified, broken_at, reason, head, anchor, base}`。
        `status` 三态（外加 empty）：intact / empty / missing / broken。
        `from_seq` 指定时跳过此前区间的哈希计算（增量校验），但仍会读取分片定位前驱。
        """
        meta = self._read_meta()
        base_seq = meta["base_seq"]
        start = max(int(from_seq or 0), base_seq + 1)
        prev = meta["base_hash"]
        expected_seq = start
        count = 0
        verified = 0
        last_seq = base_seq
        last_hash = meta["base_hash"]
        broken_at: int | None = None
        reason = ""

        for index, event in enumerate(self.iter_events(), start=1):
            if "__invalid_line__" in event:
                broken_at, reason = index, "JSON 行无法解析"
                break
            seq = int(event.get("seq") or 0)
            provided = str(event.get("hash") or "")
            if seq < start:
                # 已验证区间 / 增量起点前驱：只推进链尾状态，不重算 hash。
                last_seq, last_hash, prev, expected_seq = seq, provided, provided, seq + 1
                count += 1
                continue
            if seq != expected_seq:
                broken_at, reason = index, f"seq 不连续（期望 {expected_seq}）"
                break
            if str(event.get("prev_hash") or "") != prev:
                broken_at, reason = index, "prev_hash 与上一节点不衔接"
                break
            body = {key: value for key, value in event.items() if key != "hash"}
            if not provided or _digest(body) != provided:
                broken_at, reason = index, "事件内容 hash 不匹配（可能被篡改）"
                break
            prev, expected_seq = provided, seq + 1
            last_seq, last_hash = seq, provided
            count += 1
            verified += 1

        head = self._read_head()
        anchor = self.read_anchor()
        if broken_at is None and (head["seq"] != last_seq or head["hash"] != last_hash):
            broken_at, reason = count + 1, "head.json 与链尾不一致（可能删行或回滚）"

        # 外部锚点：识别「链 + head 一起被整体删除」以及回滚/分叉。
        status = "intact"
        if broken_at is not None:
            status = "broken"
        elif count == 0 and anchor["seq"] > 0:
            status = "missing"
            broken_at = 1
            reason = f"审计链整体缺失：外部锚点记录到第 {anchor['seq']} 条，但链文件与 head 均不存在"
        elif count == 0:
            status = "empty"
        elif anchor["seq"] > last_seq:
            status = "missing"
            broken_at = last_seq + 1
            reason = f"链尾落后于外部锚点（锚点 seq={anchor['seq']}，链尾 seq={last_seq}），疑似截断或回滚"
        elif anchor["seq"] == last_seq and anchor["hash"] != last_hash:
            status = "broken"
            broken_at = last_seq
            reason = "外部锚点与链尾 hash 不一致，疑似分叉或伪造链"
        elif anchor["seq"] < last_seq:
            status = "broken"
            broken_at = anchor["seq"] + 1
            reason = "外部锚点落后于链尾，锚点写入可能失败"

        return {
            "ok": status in ("intact", "empty"),
            "status": status,
            "count": count,
            "verified": verified,
            "broken_at": broken_at,
            "reason": reason,
            "head": head,
            "anchor": anchor,
            "base": meta,
        }

    # ------------------------------------------------------------------ #
    # 归档
    # ------------------------------------------------------------------ #
    def rotate(self, keep: int = 5) -> dict[str, Any]:
        """归档最老的分片，保留最近 `keep` 个，并把 base 前移到保留区间之前。

        归档后 `verify()` 从 `meta.json` 的 `{base_seq, base_hash}` 起校验，
        因此删除历史分片不会被误判为「链被截断」。
        """
        if keep < 1:
            raise UsageError("--keep 必须 ≥ 1")
        files = self._shard_files()
        removable = files[: max(0, len(files) - keep)]
        if not removable:
            return {"removed": 0, "kept": len(files), "base_seq": self._read_meta()["base_seq"]}
        last_event: dict[str, Any] | None = None
        for path in removable:
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict) and "hash" in item:
                    last_event = item
        if last_event is None:
            raise UsageError("待归档分片中没有有效事件，拒绝 rotate")
        atomic_write_text(
            self.meta_path,
            json.dumps(
                {
                    "base_seq": int(last_event["seq"]),
                    "base_hash": str(last_event["hash"]),
                    "rotated_at": now_iso(),
                },
                ensure_ascii=False,
                indent=2,
            ),
        )
        _harden(self.meta_path)
        for path in removable:
            try:
                path.unlink()
            except OSError:
                pass
        return {
            "removed": len(removable),
            "kept": len(files) - len(removable),
            "base_seq": int(last_event["seq"]),
        }
