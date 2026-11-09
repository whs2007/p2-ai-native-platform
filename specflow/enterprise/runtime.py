"""企业级能力门面：把审计 / RBAC / 弹性 / 作业状态机组合成一条运行时代理。

设计约束：
- 只在 `SPECFLOW_ENTERPRISE=1`（或 `SPECFLOW_AUDIT=1`）时启用，默认行为零变化；
- 单一 spec_dir 复用同一 runtime（缓存），避免 `get_platform → LocalPlatform → runtime` 递归；
- 所有能力都是 stdlib，不引入服务、数据库或中间件。
"""

from __future__ import annotations

import atexit
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from specflow import auth
from specflow.enterprise.audit import AuditLog
from specflow.enterprise.context import (
    bind_audit,
    bind_correlation,
    bind_identity,
    correlation_id,
    current_identity,
)
from specflow.enterprise.jobs import JobStore
from specflow.enterprise.rbac import Identity, PermissionDenied, Policy, TokenRegistry
from specflow.enterprise.resilience import CircuitBreaker, IdempotencyStore, ResilientPlatform

__all__ = ["EnterpriseRuntime", "bind_request", "get_runtime", "maybe_runtime"]

_RUNTIMES: dict[tuple[Any, ...], EnterpriseRuntime] = {}
_SHARED_EXECUTOR: ThreadPoolExecutor | None = None


def _executor() -> ThreadPoolExecutor:
    """全局共享一个软超时线程池，避免长驻 Web 进程反复切项目时泄漏线程。"""
    global _SHARED_EXECUTOR
    if _SHARED_EXECUTOR is None:
        _SHARED_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="specflow-platform")
    return _SHARED_EXECUTOR


def _shutdown_executors() -> None:  # pragma: no cover - 进程退出钩子
    global _SHARED_EXECUTOR
    if _SHARED_EXECUTOR is not None:
        _SHARED_EXECUTOR.shutdown(wait=False, cancel_futures=True)
        _SHARED_EXECUTOR = None


atexit.register(_shutdown_executors)


class EnterpriseRuntime:
    def __init__(self, settings: Any) -> None:
        self.settings = settings
        self.root = Path(settings.spec_dir) / "enterprise"
        self.root.mkdir(parents=True, exist_ok=True)
        self.audit = AuditLog(Path(settings.spec_dir) / "audit", enabled=True)
        self.registry = TokenRegistry(self.root / "tokens.json")
        self.policy = Policy()
        self.circuits = CircuitBreaker(
            threshold=int(getattr(settings, "breaker_threshold", 3) or 3),
            cooldown_s=float(getattr(settings, "breaker_cooldown_s", 30.0) or 0.0),
        )
        self.idempotency = IdempotencyStore(self.root / "idempotency.json")
        self.jobs = JobStore(self.root / "jobs")
        self.default_role = str(getattr(settings, "enterprise_default_role", "") or "").strip()
        self.rbac_enforced = bool(getattr(settings, "enterprise", False))
        self.retry_max = int(getattr(settings, "retry_max", 2) or 0)
        self.backoff_s = float(getattr(settings, "retry_backoff_s", 0.05) or 0.0)
        self.timeout_s = float(getattr(settings, "enterprise_timeout_s", 30.0) or 0.0)
        self.executor = _executor()
        self._resilient: ResilientPlatform | None = None
        # 启动即建立身份域（fail-fast：密钥不可写时立刻暴露，而不是等第一次审批）
        self.bootstrap_secret()

    # ------------------------------------------------------------------ #
    # 身份
    # ------------------------------------------------------------------ #
    def bootstrap_secret(self) -> None:
        legacy = auth.load_or_create_secret(Path(self.settings.spec_dir) / "platform" / "identity.key")
        self.registry.bootstrap(legacy)

    def issue_identity(self, settings: Any) -> dict[str, Any]:
        """签发/复用带 kid + jti 的身份令牌，兼容 v2.0 的 identity.json 路径。"""
        self.bootstrap_secret()
        kid, secret = self.registry.active()
        secrets = self.registry.secrets()
        store = auth.identity_path(settings)
        if store.is_file():
            try:
                saved = json.loads(store.read_text(encoding="utf-8"))
                token = str(saved.get("token") or "")
                claims = auth.verify_token(token, secrets)
                if claims.get("jti") and not self.registry.is_revoked(str(claims["jti"])):
                    return {"token": token, "secret": secret, "claims": claims, "source": "enterprise-token"}
            except Exception:
                pass
        claims = auth.default_claims(settings)
        claims["jti"] = self.registry.new_jti()
        claims["kid"] = kid
        if self.default_role and self.default_role not in claims["roles"]:
            claims["roles"] = [self.default_role]
        token = auth.issue_token(claims, secret, kid=kid)
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text(
            json.dumps(
                {"token": token, "issued_by": "specflow enterprise", **claims}, ensure_ascii=False, indent=2
            ),
            encoding="utf-8",
        )
        try:  # 身份令牌文件在 POSIX 上仅本人可读
            os.chmod(store, 0o600)
        except OSError:
            pass
        self.audit.emit(
            action="identity.issue",
            actor=str(claims.get("name") or ""),
            roles=claims.get("roles") or [],
            detail={"kid": kid, "jti": claims["jti"]},
            correlation_id=correlation_id(),
        )
        return {"token": token, "secret": secret, "claims": claims, "source": "enterprise-token"}

    def bind_identity(self, whoami: dict[str, Any] | None, *, explicit: str | None = None) -> Identity:
        who = whoami or {}
        roles = tuple(str(item) for item in (who.get("roles") or ()) if str(item).strip())
        if not roles:
            # fail-closed：平台未返回角色时只给只读权限，绝不静默获得审批权（审计 P1-14）。
            # 需要更高权限请用 SPECFLOW_ENTERPRISE_ROLE 或 `specflow auth issue --role` 显式声明。
            roles = (self.default_role,) if self.default_role else ("viewer",)
        identity = Identity(
            subject=str((explicit or "").strip() or who.get("name") or self.settings.owner),
            roles=roles,
            jti=str(who.get("jti") or ""),
            source=str(who.get("source") or "platform"),
        )
        bind_identity(identity)
        self.audit.emit(
            action="rbac.identity",
            actor=identity.subject,
            roles=identity.roles,
            detail={"jti": identity.jti, "on_behalf_of": str(explicit or "")},
            correlation_id=correlation_id(),
        )
        return identity

    def identity_for(self, settings: Any) -> Identity:
        bound = current_identity()
        if isinstance(bound, Identity):
            return bound
        who: dict[str, Any] = {}
        try:
            from specflow.platforms import get_platform

            who = dict(get_platform(settings).whoami())
        except Exception:
            pass
        return self.bind_identity(who)

    # ------------------------------------------------------------------ #
    # 权限
    # ------------------------------------------------------------------ #
    def authorize(self, identity: Identity | None, permission: str, *, resource: str = "") -> None:
        if not self.rbac_enforced:
            return
        if identity is not None and identity.jti and self.registry.is_revoked(identity.jti):
            self.audit.emit(
                action="rbac.revoked",
                outcome="denied",
                actor=identity.subject,
                resource=resource,
                detail={"jti": identity.jti, "permission": permission},
                correlation_id=correlation_id(),
            )
            raise PermissionDenied(
                f"身份令牌已被撤销：{identity.jti}", hint="重新执行 specflow auth issue 签发新令牌"
            )
        self.policy.authorize(
            identity,
            permission,
            resource=resource,
            audit=self.audit,
            correlation_id=correlation_id(),
        )

    # ------------------------------------------------------------------ #
    # 代理与快照
    # ------------------------------------------------------------------ #
    def wrap(self, inner: Any) -> ResilientPlatform:
        if self._resilient is None or self._resilient._inner is not inner:
            previous = self._resilient
            proxy = ResilientPlatform(
                inner,
                self,
                retry_max=self.retry_max,
                backoff_s=self.backoff_s,
                timeout_s=self.timeout_s,
            )
            if previous is not None:
                proxy.call_count = previous.call_count
                proxy.retry_count = previous.retry_count
                proxy.idempotent_hits = previous.idempotent_hits
            self._resilient = proxy
        return self._resilient

    def snapshot(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "rbac_enforced": self.rbac_enforced,
            "default_role": self.default_role,
            "audit": self.audit.verify(),
            "tokens": self.registry.snapshot(),
            "circuits": self.circuits.snapshot(),
            "idempotency": self.idempotency.snapshot(),
            "jobs": self.jobs.snapshot(),
            "resilient": self._resilient.snapshot() if self._resilient else {},
        }


def get_runtime(settings: Any) -> EnterpriseRuntime:
    # 缓存 key 必须覆盖所有影响行为的配置，否则改了熔断/超时仍复用旧实例（审计 P1-19）。
    key = (
        str(settings.spec_dir),
        bool(getattr(settings, "enterprise", False)),
        bool(getattr(settings, "audit_enabled", False)),
        str(getattr(settings, "enterprise_default_role", "")),
        int(getattr(settings, "retry_max", 2) or 0),
        float(getattr(settings, "retry_backoff_s", 0.05) or 0.0),
        int(getattr(settings, "breaker_threshold", 3) or 0),
        float(getattr(settings, "breaker_cooldown_s", 30.0) or 0.0),
        float(getattr(settings, "enterprise_timeout_s", 30.0) or 0.0),
        bool(getattr(settings, "static_checks", False)),
    )
    if key not in _RUNTIMES:
        _RUNTIMES[key] = EnterpriseRuntime(settings)
    return _RUNTIMES[key]


def maybe_runtime(settings: Any) -> EnterpriseRuntime | None:
    if getattr(settings, "enterprise", False) or getattr(settings, "audit_enabled", False):
        return get_runtime(settings)
    return None


def bind_request(settings: Any, *, explicit: str | None = None) -> EnterpriseRuntime | None:
    """CLI / hook 入口调用：建立 correlation id、审计日志与已认证身份。"""
    runtime = maybe_runtime(settings)
    if runtime is None:
        return None
    if not correlation_id():
        bind_correlation()
    bind_audit(runtime.audit)
    if current_identity() is None:
        who: dict[str, Any] = {}
        try:
            from specflow.platforms import get_platform

            who = dict(get_platform(settings).whoami())
        except Exception:
            pass
        runtime.bind_identity(who, explicit=explicit)
    return runtime
