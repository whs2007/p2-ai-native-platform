"""弹性调用层：重试退避 / 熔断 / 幂等 / 软超时 / 全量调用审计。

`ResilientPlatform` 是 `PlatformAdapter` 的透明代理，12 个方法的返回键不变，
调用方（runner / hooks / CLI）无需感知；只在 `SPECFLOW_ENTERPRISE=1` 时挂载。
零依赖：线程池做软超时（Windows 无 SIGALRM），超时后台调用仍会跑完，
因此超时只用于「不再等待」，不宣称强杀子进程。
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import random
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from specflow.errors import PlatformError
from specflow.util import atomic_write_text, now_iso

__all__ = [
    "IDEMPOTENT_METHODS",
    "CircuitBreaker",
    "IdempotencyStore",
    "PlatformTimeout",
    "ResilientPlatform",
    "is_retryable",
]

_MISSING = object()

#: 只有「写动作」才允许调用级幂等缓存。
#: pipeline_trigger / pipeline_status / docs_get / feature_contract 等只读或
#: 触发类方法必须每次真实调用 —— 否则 QA 会拿到上一轮的 run 结果（审计 P0-5）。
IDEMPOTENT_METHODS: frozenset[str] = frozenset(
    {
        "feature_create",
        "feature_bind",
        "docs_claim",
        "rpc_call",
    }
)


class PlatformTimeout(PlatformError):
    """平台调用超过配置的等待上限。"""


def is_retryable(exc: BaseException) -> bool:
    """只有传输/平台类故障重试；参数、权限、门控类错误立即失败。"""
    return isinstance(exc, (PlatformError, FutureTimeout, TimeoutError, OSError, ConnectionError))


def _retryable(exc: BaseException) -> bool:
    return is_retryable(exc)


@dataclass
class _BreakerState:
    failures: int = 0
    state: str = "closed"
    opened_at: float = 0.0
    last_error: str = ""


class CircuitBreaker:
    """closed →（连续失败达阈值）open →（冷却结束）half_open → closed。"""

    def __init__(
        self,
        *,
        threshold: int = 3,
        cooldown_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.threshold = max(1, int(threshold))
        self.cooldown_s = max(0.0, float(cooldown_s))
        self._clock = clock
        self._states: dict[str, _BreakerState] = {}
        self._lock = threading.Lock()

    def _state(self, key: str) -> _BreakerState:
        return self._states.setdefault(key, _BreakerState())

    def allow(self, key: str) -> bool:
        with self._lock:
            state = self._state(key)
            if state.state == "open":
                if self._clock() - state.opened_at >= self.cooldown_s:
                    state.state = "half_open"
                    return True
                return False
            return True

    def success(self, key: str) -> None:
        with self._lock:
            self._states[key] = _BreakerState()

    def failure(self, key: str, error: BaseException | None = None) -> None:
        with self._lock:
            state = self._state(key)
            state.failures += 1
            state.last_error = str(error or "")[:200]
            if state.state == "half_open" or state.failures >= self.threshold:
                state.state = "open"
                state.opened_at = self._clock()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                key: {
                    "state": value.state,
                    "failures": value.failures,
                    "last_error": value.last_error,
                }
                for key, value in self._states.items()
            }


class IdempotencyStore:
    """参数级幂等：同 method + 同参数直接返回首次结果，不重复触发写动作。

    加固（审计 P0-5 / P2）：
    - TTL 默认 600s，过期条目惰性清理（缓存不能永久替代真实调用）；
    - 条目数上限，超出淘汰最老，避免文件无限膨胀；
    - 内存缓存 + (mtime_ns, size) 指纹，避免每次调用全量读 JSON；
    - 文件在 POSIX 上收紧到 0600。

    注：这是调用级幂等（防止重试放大），不是业务级幂等（不替代服务端去重表）。
    """

    def __init__(self, path: Path, *, ttl_s: float = 600.0, max_entries: int = 1000) -> None:
        self.path = Path(path)
        self.ttl_s = max(0.0, float(ttl_s))
        self.max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._cache: dict[str, Any] | None = None
        self._stamp_cache: tuple[int, int] | None = None

    def _stamp(self) -> tuple[int, int] | None:
        try:
            info = self.path.stat()
            return (info.st_mtime_ns, info.st_size)
        except OSError:
            return None

    def _load(self) -> dict[str, Any]:
        stamp = self._stamp()
        if self._cache is not None and stamp == self._stamp_cache:
            return dict(self._cache)
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        self._cache = data
        self._stamp_cache = stamp
        return dict(data)

    @staticmethod
    def _expired(entry: Mapping[str, Any], ttl_s: float, now: float) -> bool:
        if ttl_s <= 0:
            return False
        raw = entry.get("ts_epoch")
        if raw is None:
            try:
                raw = datetime.fromisoformat(str(entry.get("ts") or "")).timestamp()
            except (TypeError, ValueError):
                return True
        try:
            return now - float(raw) > ttl_s
        except (TypeError, ValueError):
            return True

    def _prune(self, data: dict[str, Any], now: float) -> dict[str, Any]:
        return {
            key: value
            for key, value in data.items()
            if not (isinstance(value, dict) and self._expired(value, self.ttl_s, now))
        }

    @staticmethod
    def key(method: str, args: Any, kwargs: Mapping[str, Any]) -> str:
        try:
            body = json.dumps({"m": method, "a": args, "k": dict(kwargs)}, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            body = f"{method}|{args!r}|{dict(kwargs)!r}"
        return hashlib.sha256(body.encode("utf-8")).hexdigest()[:24]

    def get(self, key: str) -> Any:
        with self._lock:
            data = self._prune(self._load(), time.time())
            entry = data.get(key)
            return entry.get("value", _MISSING) if isinstance(entry, dict) else _MISSING

    def put(self, key: str, value: Any) -> bool:
        try:
            json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            return False
        with self._lock:
            now = time.time()
            data = self._prune(self._load(), now)
            if len(data) >= self.max_entries:
                oldest = sorted(data.items(), key=lambda item: str(item[1].get("ts") or ""))[
                    : len(data) - self.max_entries + 1
                ]
                for old_key, _ in oldest:
                    data.pop(old_key, None)
            data[key] = {"ts": now_iso(), "ts_epoch": now, "value": value}
            atomic_write_text(self.path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
            self._cache = data
            self._stamp_cache = self._stamp()
        return True

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            data = self._prune(self._load(), time.time())
        return {
            "entries": len(data),
            "ttl_s": self.ttl_s,
            "max_entries": self.max_entries,
            "path": str(self.path),
        }


def _json_safe(value: Any) -> bool:
    try:
        json.dumps(value, ensure_ascii=False)
        return True
    except (TypeError, ValueError):
        return False


class ResilientPlatform:
    """透明代理：所有方法共享重试 / 熔断 / 幂等 / 超时 / 审计策略。"""

    def __init__(
        self,
        inner: Any,
        runtime: Any,
        *,
        retry_max: int = 2,
        backoff_s: float = 0.05,
        timeout_s: float = 30.0,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self._inner = inner
        self._runtime = runtime
        self.retry_max = max(0, int(retry_max))
        self.backoff_s = max(0.0, float(backoff_s))
        self.timeout_s = max(0.0, float(timeout_s))
        self._sleeper = sleeper
        self.call_count = 0
        self.retry_count = 0
        self.idempotent_hits = 0

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr
        return functools.partial(self._invoke, name)

    @staticmethod
    def _breaker_key(name: str, args: tuple[Any, ...]) -> str:
        """熔断粒度 = 方法 + 首个标量目标，避免所有 rpc 共用一个熔断器。"""
        target = ""
        if args:
            head = args[0]
            if isinstance(head, (str, int, float, bool)) and len(str(head)) <= 80:
                target = str(head)
        return f"{name}:{target}" if target else name

    def _call_once(self, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        fn = functools.partial(getattr(self._inner, name), *args, **kwargs)
        if self.timeout_s <= 0:
            return fn()
        future = self._runtime.executor.submit(fn)
        try:
            return future.result(timeout=self.timeout_s)
        except FutureTimeout as exc:
            future.cancel()
            raise PlatformTimeout(f"平台调用 {name} 超过 {self.timeout_s}s 仍未返回") from exc

    def _invoke(self, name: str, *args: Any, **kwargs: Any) -> Any:
        from specflow.enterprise.context import correlation_id

        runtime = self._runtime
        idem = runtime.idempotency
        # 只读 / 触发类方法绝不缓存：缓存会让 QA 拿到上一轮的 pipeline 结果。
        cacheable = name in IDEMPOTENT_METHODS
        key = IdempotencyStore.key(name, args, kwargs) if cacheable else ""
        if cacheable:
            cached = idem.get(key)
            if cached is not _MISSING:
                self.idempotent_hits += 1
                return cached
        breaker_key = self._breaker_key(name, args)
        if not runtime.circuits.allow(breaker_key):
            runtime.audit.emit(
                action=f"platform.{name}",
                outcome="blocked",
                resource=name,
                detail={"reason": "circuit_open"},
                correlation_id=correlation_id(),
            )
            raise PlatformError(f"平台调用 {name} 已被熔断（连续失败，冷却中）")

        started = time.monotonic()
        attempts = 0
        while True:
            attempts += 1
            self.call_count += 1
            try:
                result = self._call_once(name, args, kwargs)
                runtime.circuits.success(breaker_key)
                if cacheable and _json_safe(result):
                    idem.put(key, result)
                runtime.audit.emit(
                    action=f"platform.{name}",
                    outcome="ok",
                    resource=name,
                    detail={"attempts": attempts, "duration_s": round(time.monotonic() - started, 3)},
                    correlation_id=correlation_id(),
                )
                return result
            except BaseException as exc:
                if not _retryable(exc) or attempts > self.retry_max:
                    runtime.circuits.failure(breaker_key, exc)
                    runtime.audit.emit(
                        action=f"platform.{name}",
                        outcome="error",
                        resource=name,
                        detail={
                            "attempts": attempts,
                            "error_type": type(exc).__name__,
                            "error": str(exc)[:200],
                        },
                        correlation_id=correlation_id(),
                    )
                    raise
                self.retry_count += 1
                delay = self.backoff_s * (2 ** (attempts - 1))
                delay += random.uniform(0, self.backoff_s * 0.25) if self.backoff_s else 0.0
                self._sleeper(delay)

    def snapshot(self) -> dict[str, Any]:
        return {
            "call_count": self.call_count,
            "retry_count": self.retry_count,
            "idempotent_hits": self.idempotent_hits,
            "circuits": self._runtime.circuits.snapshot(),
            "idempotency": self._runtime.idempotency.snapshot(),
        }
