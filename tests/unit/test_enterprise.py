"""企业级工程能力层单测：审计链 / RBAC / 密钥生命周期 / 弹性 / 作业状态机 / 知识库治理。

全部使用 tmp_path 与伪时钟，零网络、零外部依赖，不触碰用户主目录。
"""

from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path

import pytest

from specflow import auth
from specflow.config import Settings
from specflow.enterprise import audit as audit_mod
from specflow.enterprise.audit import AuditContention, AuditLog
from specflow.enterprise.jobs import IllegalJobTransition, JobStore
from specflow.enterprise.rbac import Identity, PermissionDenied, Policy, TokenRegistry
from specflow.enterprise.resilience import (
    CircuitBreaker,
    IdempotencyStore,
    PlatformTimeout,
    ResilientPlatform,
)
from specflow.enterprise.runtime import EnterpriseRuntime
from specflow.errors import PlatformError, SpecflowError, UsageError
from specflow.org_knowledge import ConcurrentPublish, OrgStore


def settings_at(root: Path, **overrides):
    base = {"LLM_MODE": "mock", "PLATFORM_MODE": "mock", "SPECFLOW_OWNER": "alice"}
    base.update(overrides)
    return Settings.load(project_dir=root, overrides=base)


# ---------------------------------------------------------------------- #
# 审计链
# ---------------------------------------------------------------------- #
def test_audit_chain_verifies(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit")
    for index in range(4):
        log.emit(action=f"demo.{index}", actor="alice", roles=("admin",), detail={"i": index})
    report = log.verify()
    assert report["ok"] is True
    assert report["count"] == 4
    assert report["head"]["seq"] == 4
    assert len({event["hash"] for event in log.events()}) == 4


@pytest.mark.parametrize("mutation", ["detail", "delete-line", "head"])
def test_audit_chain_detects_tampering(tmp_path: Path, mutation: str) -> None:
    log = AuditLog(tmp_path / "audit")
    log.emit(action="one", detail={"amount": 1})
    log.emit(action="two", detail={"amount": 2})
    log.emit(action="three", detail={"amount": 3})
    lines = log.chain_path.read_text(encoding="utf-8").splitlines()
    if mutation == "detail":
        event = json.loads(lines[1])
        event["detail"]["amount"] = 999
        lines[1] = json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    elif mutation == "delete-line":
        lines.pop(1)
    else:
        head = json.loads(log.head_path.read_text(encoding="utf-8"))
        head["seq"] = 99
        log.head_path.write_text(json.dumps(head), encoding="utf-8")
    log.chain_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    report = log.verify()
    assert report["ok"] is False
    assert report["broken_at"] is not None
    assert report["reason"]


def test_audit_disabled_writes_nothing(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit", enabled=False)
    assert log.emit(action="noop") is None
    assert not log.chain_path.exists()
    assert log.verify()["count"] == 0


def test_audit_from_settings_respects_flag(tmp_path: Path) -> None:
    assert AuditLog.from_settings(settings_at(tmp_path)).enabled is False
    assert AuditLog.from_settings(settings_at(tmp_path, SPECFLOW_AUDIT="1")).enabled is True
    assert AuditLog.from_settings(settings_at(tmp_path, SPECFLOW_ENTERPRISE="1")).enabled is True


# --- 审计 P0-3 / P0-4 / T1-6 回归 ------------------------------------- #
def test_p0_3_lock_failure_refuses_write(tmp_path: Path) -> None:
    """拿不到跨进程锁时绝不写链，否则 seq 会重复、prev_hash 会断裂。"""
    log = AuditLog(tmp_path / "audit")
    log._acquire = lambda: False  # type: ignore[method-assign]
    with pytest.raises(AuditContention, match="锁竞争超时"):
        log.emit(action="probe.lock_failed", actor="probe")
    assert log.events() == []
    assert not log.chain_path.exists()


def test_stale_lock_is_reclaimed(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit")
    log.root.mkdir(parents=True, exist_ok=True)
    log.lock_path.write_text(json.dumps({"pid": 999999, "ts": time.time() - 30}), encoding="utf-8")
    assert log.emit(action="probe.after_stale_lock") is not None
    assert log.verify()["ok"] is True


def test_p0_4_whole_chain_deletion_is_detected(tmp_path: Path) -> None:
    """链 + head 被整体删除后不能报「完整」；外部锚点必须报 missing。"""
    root = tmp_path / "audit"
    log = AuditLog(root)
    for index in range(3):
        log.emit(action=f"probe.{index}")
    assert log.verify()["status"] == "intact"
    # 用「整目录搬走」模拟整体删除：verify 的判据是「链文件与 head 都不在原路径」，
    # 重命名与删除在这一点上等价，但不依赖目录删除权限——受限沙箱里 rmdir 会被
    # 直接拒绝（WinError 5），那样红的是环境而不是代码。锚点在 root 之外，得以幸存。
    root.rename(tmp_path / "audit.gone")
    report = AuditLog(root).verify()
    assert report["ok"] is False
    assert report["status"] == "missing"
    assert report["anchor"]["seq"] == 3
    assert "整体缺失" in report["reason"]


def test_fresh_uninitialized_chain_is_empty_not_missing(tmp_path: Path) -> None:
    """从未写入过的链是 empty（正常初始状态），不能让 doctor 误报 FAIL。"""
    report = AuditLog(tmp_path / "audit").verify()
    assert report["ok"] is True
    assert report["status"] == "empty"


def test_anchor_detects_rollback(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit")
    for index in range(3):
        log.emit(action=f"probe.{index}")
    events = log.events()
    log.chain_path.write_text(
        json.dumps(events[0], sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8"
    )
    log.head_path.write_text(json.dumps({"seq": 1, "hash": events[0]["hash"]}), encoding="utf-8")
    report = log.verify()
    assert report["status"] == "missing"
    assert report["ok"] is False


def test_sharding_and_incremental_verify(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(audit_mod, "SHARD_SIZE", 2)
    log = AuditLog(tmp_path / "audit")
    for index in range(8):
        log.emit(action=f"shard.{index}")
    assert (tmp_path / "audit" / "chain.0003.jsonl").is_file()
    assert [event["seq"] for event in log.events()] == list(range(1, 9))
    full = log.verify()
    assert full["ok"] is True and full["count"] == 8
    partial = log.verify(from_seq=7)
    assert partial["ok"] is True
    assert partial["verified"] == 2


def test_rotate_keeps_chain_verifiable(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(audit_mod, "SHARD_SIZE", 2)
    log = AuditLog(tmp_path / "audit")
    for index in range(8):
        log.emit(action=f"shard.{index}")
    result = log.rotate(keep=2)
    assert result["removed"] == 2
    assert result["base_seq"] == 4
    report = log.verify()
    assert report["ok"] is True, report["reason"]
    assert report["base"]["base_seq"] == 4


@pytest.mark.skipif(os.name == "nt", reason="Windows ACL 不映射 POSIX mode")
def test_audit_files_are_private_on_posix(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit")
    log.emit(action="probe.permissions")
    for path in (log.chain_path, log.head_path, log.anchor_path):
        assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0


# ---------------------------------------------------------------------- #
# RBAC 与令牌生命周期
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "role,permission,allowed",
    [
        ("viewer", "stage:read", True),
        ("viewer", "gate:approve", False),
        ("developer", "stage:run", True),
        ("developer", "org:publish", False),
        ("gate-approver", "gate:approve", True),
        ("gate-approver", "identity:rotate", False),
        ("admin", "identity:rotate", True),
        ("unknown-role", "stage:read", False),
    ],
)
def test_role_permission_matrix(role: str, permission: str, allowed: bool) -> None:
    assert Policy().allows(Identity("u", (role,)), permission) is allowed


def test_authorize_denies_and_audits(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit")
    with pytest.raises(PermissionDenied) as exc:
        Policy().authorize(Identity("bob", ("viewer",)), "gate:approve", resource="design", audit=log)
    assert "权限不足" in str(exc.value)
    assert exc.value.exit_code == 2
    outcomes = [event["outcome"] for event in log.events()]
    assert outcomes == ["denied"]
    Policy().authorize(Identity("alice", ("admin",)), "gate:approve", audit=log)
    assert [event["outcome"] for event in log.events()] == ["denied", "ok"]


def test_token_registry_bootstrap_is_idempotent(tmp_path: Path) -> None:
    registry = TokenRegistry(tmp_path / "tokens.json")
    first = registry.bootstrap(b"same-secret")
    assert registry.bootstrap(b"same-secret") == first
    assert len(registry.secrets()) == 1


def test_rotate_keeps_old_key_and_old_token_verifiable(tmp_path: Path) -> None:
    registry = TokenRegistry(tmp_path / "tokens.json")
    old_kid = registry.bootstrap(b"legacy")
    old_secret = registry.secrets()[old_kid]
    old_token = auth.issue_token({"sub": "alice"}, old_secret, kid=old_kid)
    new_kid = registry.rotate()
    assert new_kid != old_kid
    assert len(registry.secrets()) == 2
    assert auth.verify_token(old_token, registry.secrets())["sub"] == "alice"
    fresh = registry.active()
    assert (
        auth.verify_token(auth.issue_token({"sub": "bob"}, fresh[1], kid=fresh[0]), registry.secrets())["sub"]
        == "bob"
    )


def test_verify_token_single_secret_backward_compatible() -> None:
    token = auth.issue_token({"sub": "alice"}, b"secret")
    assert auth.verify_token(token, b"secret")["sub"] == "alice"
    with pytest.raises(PlatformError):
        auth.verify_token(token, b"wrong")


def test_verify_token_unknown_kid_fails_closed() -> None:
    token = auth.issue_token({"sub": "alice"}, b"secret", kid="k-abc")
    with pytest.raises(PlatformError, match="没有对应密钥"):
        auth.verify_token(token, {"k-1": b"a", "k-2": b"b"})


def test_revoke_jti(tmp_path: Path) -> None:
    registry = TokenRegistry(tmp_path / "tokens.json")
    jti = registry.new_jti()
    assert registry.is_revoked(jti) is False
    registry.revoke(jti, by="admin", reason="离职")
    assert registry.is_revoked(jti) is True
    assert registry.revocations()[0]["reason"] == "离职"
    with pytest.raises(SpecflowError, match="jti 不能为空"):
        registry.revoke("")


def test_runtime_rejects_revoked_identity(tmp_path: Path) -> None:
    runtime = EnterpriseRuntime(settings_at(tmp_path, SPECFLOW_ENTERPRISE="1"))
    identity = Identity("alice", ("gate-approver",), jti="jti-revoked")
    runtime.registry.revoke("jti-revoked", by="admin")
    with pytest.raises(PermissionDenied, match="已被撤销"):
        runtime.authorize(identity, "gate:approve")


def test_issue_identity_has_kid_and_jti(tmp_path: Path) -> None:
    settings = settings_at(tmp_path, SPECFLOW_ENTERPRISE="1", PLATFORM_MODE="mock")
    runtime = EnterpriseRuntime(settings)
    issued = runtime.issue_identity(settings)
    assert issued["claims"]["jti"].startswith("jti-")
    assert issued["claims"]["kid"] == runtime.registry.active()[0]
    assert auth.verify_token(issued["token"], runtime.registry.secrets())["jti"] == issued["claims"]["jti"]
    reused = runtime.issue_identity(settings)
    assert reused["token"] == issued["token"]


# ---------------------------------------------------------------------- #
# 弹性
# ---------------------------------------------------------------------- #
def test_circuit_breaker_state_machine() -> None:
    now = [0.0]
    breaker = CircuitBreaker(threshold=2, cooldown_s=10.0, clock=lambda: now[0])
    assert breaker.allow("rpc") is True
    breaker.failure("rpc", PlatformError("x"))
    assert breaker.allow("rpc") is True
    breaker.failure("rpc", PlatformError("x"))
    assert breaker.snapshot()["rpc"]["state"] == "open"
    assert breaker.allow("rpc") is False
    now[0] = 11.0
    assert breaker.allow("rpc") is True
    assert breaker.snapshot()["rpc"]["state"] == "half_open"
    breaker.failure("rpc", PlatformError("x"))
    assert breaker.allow("rpc") is False
    now[0] = 25.0
    assert breaker.allow("rpc") is True
    breaker.success("rpc")
    assert breaker.snapshot()["rpc"]["state"] == "closed"


def test_idempotency_store(tmp_path: Path) -> None:
    store = IdempotencyStore(tmp_path / "idem.json")
    key = IdempotencyStore.key("ping", ("a",), {"x": 1})
    assert not isinstance(store.get(key), dict)
    assert store.put(key, {"ok": True}) is True
    assert store.get(key) == {"ok": True}
    assert store.put("other", b"not-json") is False
    assert store.snapshot()["entries"] == 1


def test_idempotency_ttl_expires(tmp_path: Path) -> None:
    store = IdempotencyStore(tmp_path / "idem.json", ttl_s=0.01)
    key = IdempotencyStore.key("feature_create", ("F",), {})
    store.put(key, {"ok": 1})
    time.sleep(0.02)
    assert not isinstance(store.get(key), dict)


def test_idempotency_entry_cap(tmp_path: Path) -> None:
    store = IdempotencyStore(tmp_path / "idem.json", ttl_s=0, max_entries=2)
    for index in range(5):
        store.put(f"k{index}", index)
    assert store.snapshot()["entries"] == 2


class _FlakyPlatform:
    def __init__(self, failures: int = 0, delay: float = 0.0) -> None:
        self.failures = failures
        self.delay = delay
        self.calls = 0

    def ping(self, value: str = "x") -> dict:
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        if self.calls <= self.failures:
            raise PlatformError("transient")
        return {"ok": True, "value": value}

    def feature_create(self, name: str, owner: str = "alice") -> dict:
        self.create_calls = getattr(self, "create_calls", 0) + 1
        return {"feature_id": "FEAT-1", "name": name, "owner": owner}

    def pipeline_trigger(self, branch: str) -> dict:
        self.trigger_calls = getattr(self, "trigger_calls", 0) + 1
        return {"run_id": f"RUN-{self.trigger_calls}", "branch": branch}


def _proxy(root: Path, inner, *, retry_max: int = 2, timeout_s: float = 0.0):
    runtime = EnterpriseRuntime(settings_at(root, SPECFLOW_ENTERPRISE="1"))
    return ResilientPlatform(
        inner,
        runtime,
        retry_max=retry_max,
        backoff_s=0.0,
        timeout_s=timeout_s,
        sleeper=lambda _: None,
    )


def test_resilient_retries_then_succeeds(tmp_path: Path) -> None:
    inner = _FlakyPlatform(failures=2)
    proxy = _proxy(tmp_path, inner)
    assert proxy.ping("hello") == {"ok": True, "value": "hello"}
    assert inner.calls == 3
    assert proxy.retry_count == 2
    events = [event for event in proxy._runtime.audit.events() if event["action"] == "platform.ping"]
    assert events and events[-1]["detail"]["attempts"] == 3


def test_resilient_non_retryable_error_fails_fast(tmp_path: Path) -> None:
    class Bad:
        def __init__(self) -> None:
            self.calls = 0

        def ping(self) -> dict:
            self.calls += 1
            raise UsageError("bad args")

    inner = Bad()
    proxy = _proxy(tmp_path, inner)
    with pytest.raises(UsageError):
        proxy.ping()
    assert inner.calls == 1
    assert proxy.retry_count == 0


def test_resilient_idempotent_call_not_repeated(tmp_path: Path) -> None:
    """写动作（feature_create）仍然享受调用级幂等。"""
    inner = _FlakyPlatform()
    proxy = _proxy(tmp_path, inner)
    first = proxy.feature_create("F-1", "alice")
    second = proxy.feature_create("F-1", "alice")
    assert first == second
    assert inner.create_calls == 1
    assert proxy.idempotent_hits == 1


def test_p0_5_read_and_trigger_methods_are_never_cached(tmp_path: Path) -> None:
    """审计 P0-5：pipeline_trigger / ping 必须每次真跑，不能命中幂等缓存。"""
    inner = _FlakyPlatform()
    proxy = _proxy(tmp_path, inner)
    first = proxy.pipeline_trigger("main")
    second = proxy.pipeline_trigger("main")
    assert first["run_id"] != second["run_id"]
    assert inner.trigger_calls == 2
    proxy.ping("x")
    proxy.ping("x")
    assert inner.calls == 2
    assert proxy.idempotent_hits == 0


def test_breaker_is_scoped_by_target(tmp_path: Path) -> None:
    from specflow.enterprise.resilience import CircuitBreaker

    breaker = CircuitBreaker(threshold=1)
    breaker.failure("rpc_call:svc.a")
    assert breaker.allow("rpc_call:svc.a") is False
    assert breaker.allow("rpc_call:svc.b") is True


def test_resilient_soft_timeout(tmp_path: Path) -> None:
    inner = _FlakyPlatform(delay=0.25)
    proxy = _proxy(tmp_path, inner, retry_max=0, timeout_s=0.02)
    with pytest.raises(PlatformTimeout):
        proxy.ping()


# ---------------------------------------------------------------------- #
# CI 作业状态机
# ---------------------------------------------------------------------- #
def test_job_lifecycle_and_illegal_transition(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "jobs")
    job = store.create("RUN-1", timeout_s=30.0, correlation_id="REQ-1")
    assert job.state == "queued"
    store.transition(job.job_id, "running")
    final = store.transition(job.job_id, "passed", by="runner")
    assert final.terminal is True
    assert [item["to"] for item in final.history] == ["queued", "running", "passed"]
    with pytest.raises(IllegalJobTransition):
        store.transition(job.job_id, "running")


def test_job_cancel_and_replay(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "jobs")
    job = store.create("RUN-2")
    store.cancel(job.job_id, by="alice", reason="不需要了")
    assert store.get(job.job_id).state == "cancelled"
    replay = store.replay(job.job_id)
    assert replay.attempt == 2
    assert replay.replay_of == job.job_id
    assert replay.state == "queued"
    assert store.snapshot()["total"] == 2


def test_job_timeout_watchdog(tmp_path: Path) -> None:
    """用作业自己的历史时间做基准，不依赖真实时钟，避免慢机器上偶发超时。"""
    from datetime import datetime

    store = JobStore(tmp_path / "jobs")
    job = store.create("RUN-3", timeout_s=60.0)
    running = store.transition(job.job_id, "running")
    started = next(item["at"] for item in reversed(running.history) if item["to"] == "running")
    base = datetime.fromisoformat(started).timestamp()
    assert store.check_timeout(job.job_id, now=base + 1).state == "running"
    assert store.check_timeout(job.job_id, now=base + 61).state == "timed_out"


def test_p2_replay_passed_requires_force(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "jobs")
    job = store.create("RUN-4")
    store.transition(job.job_id, "running")
    store.transition(job.job_id, "passed")
    with pytest.raises(IllegalJobTransition, match="已通过"):
        store.replay(job.job_id)
    assert store.replay(job.job_id, force=True).attempt == 2


def test_p2_job_id_path_traversal_rejected(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "jobs")
    with pytest.raises(IllegalJobTransition, match="非法作业 id"):
        store.get("../../etc/passwd")


# ---------------------------------------------------------------------- #
# 组织知识库治理
# ---------------------------------------------------------------------- #
def _org(root: Path) -> OrgStore:
    return OrgStore(root, enabled=True)


def test_org_publish_provenance_and_dedupe(tmp_path: Path) -> None:
    org = _org(tmp_path / "org")
    result = org.publish(
        project="p2",
        requirement="visit-import",
        rules=[{"id": "R-01", "text": "使用 pathlib 读写文件"}],
        conflicts=["与 R-02 冲突"],
        version="v0.3",
        by="alice",
    )
    assert result["published"] == ["R-01"]
    assert result["schema_version"] == 2
    rule = org.rules()[0]
    assert rule["schema_version"] == 2
    assert rule["content_hash"] and "correlation_id" in rule and "approved_by_jti" in rule
    assert rule["source_project"] == "p2" and rule["approved_by"] == "alice"
    duplicate = org.publish(
        project="p2",
        requirement="visit-import",
        rules=[{"id": "R-01", "text": "使用 pathlib 读写文件"}],
        by="alice",
    )
    assert duplicate["skipped_duplicate"] == ["R-01"]
    assert org.summary()["schema_version"] == 2


def test_org_conflict_resolution(tmp_path: Path) -> None:
    org = _org(tmp_path / "org")
    org.publish(project="p", requirement="r", rules=[], conflicts=["规则冲突A"], by="alice")
    pending = org.conflicts()
    assert len(pending) == 1 and pending[0]["conflict_id"].startswith("CF-")
    org.resolve_conflict(pending[0]["conflict_id"], resolution="accept", by="bob")
    assert org.conflicts() == []
    assert len(org.conflicts(pending_only=False)) == 2


def test_org_retract_keeps_history(tmp_path: Path) -> None:
    org = _org(tmp_path / "org")
    org.publish(project="p", requirement="r", rules=[{"id": "R-01", "text": "规则一"}], by="alice")
    assert len(org.rules()) == 1
    assert org.retract("R-01", by="bob", reason="已过时")["retracted"] is True
    assert org.rules() == []
    assert org.summary()["retracted_count"] == 1
    assert any(item.get("status") == "retracted" for item in org._read_lines(org.rules_path))
    with pytest.raises(SpecflowError, match="规则不存在或已撤回"):
        org.retract("R-01", by="bob")


def test_org_export_import_bundle(tmp_path: Path) -> None:
    source = _org(tmp_path / "org-a")
    source.publish(project="p", requirement="r", rules=[{"id": "R-01", "text": "规则一"}], by="alice")
    bundle = tmp_path / "bundle.json"
    exported = source.export_bundle(bundle)
    assert exported["rules"] == 1 and exported["sha256"]
    assert json.loads(bundle.read_text(encoding="utf-8"))["kind"] == "specflow-org-bundle"
    target = _org(tmp_path / "org-b")
    assert target.import_bundle(bundle, by="bob")["imported"] == 1
    assert target.import_bundle(bundle, by="bob")["skipped_duplicate"] == ["R-01"]


def test_org_publish_cas_detects_concurrent_writer(tmp_path: Path) -> None:
    org = _org(tmp_path / "org")
    original = org._append

    def sneaky(path, record):
        original(path, record)
        if path == org.rules_path and record.get("text"):
            original(path, {"id": "ORG-INTRUDER", "text": "外部并发写入", "status": "verified"})

    org._append = sneaky  # type: ignore[method-assign]
    with pytest.raises(ConcurrentPublish, match="CAS 失败"):
        org.publish(project="p", requirement="r", rules=[{"id": "R-01", "text": "规则一"}], by="alice")


def test_org_disabled_is_noop(tmp_path: Path) -> None:
    org = OrgStore(tmp_path / "org", enabled=False)
    result = org.publish(project="p", requirement="r", rules=[{"id": "R-1", "text": "x"}], by="a")
    assert result["enabled"] is False and result["published"] == []
    assert org.inject_agents_md(tmp_path / "AGENTS.md")["enabled"] is False


# ---------------------------------------------------------------------- #
# 配置档
# ---------------------------------------------------------------------- #
def test_enterprise_settings_defaults(tmp_path: Path) -> None:
    plain = settings_at(tmp_path)
    assert plain.enterprise is False and plain.enterprise_enabled is False
    assert plain.effective_static_checks is False
    enabled = settings_at(tmp_path, SPECFLOW_ENTERPRISE="1")
    assert enabled.enterprise is True and enabled.enterprise_enabled is True
    assert enabled.effective_static_checks is True
    assert enabled.breaker_threshold == 3 and enabled.retry_max == 2


def test_runtime_snapshot_shape(tmp_path: Path) -> None:
    runtime = EnterpriseRuntime(settings_at(tmp_path, SPECFLOW_ENTERPRISE="1"))
    runtime.audit.emit(action="snapshot.probe")
    data = runtime.snapshot()
    assert data["enabled"] is True and data["rbac_enforced"] is True
    assert data["audit"]["ok"] is True and data["audit"]["count"] == 1
    assert data["tokens"]["key_count"] >= 1
    assert "jobs" in data and "circuits" in data


# ---------------------------------------------------------------------- #
# 企业档 CLI 入口：bind_request（cli.main 每条命令都先过它）
# ---------------------------------------------------------------------- #
def test_bind_request_is_noop_without_enterprise(tmp_path: Path) -> None:
    """默认档位零变化：不建 runtime、不碰审计、不写任何文件。"""
    from specflow.enterprise.runtime import bind_request

    settings = settings_at(tmp_path)
    assert getattr(settings, "enterprise", False) is False
    assert bind_request(settings) is None
    assert not (settings.spec_dir / "audit").exists()


def test_bind_request_binds_correlation_audit_and_identity(tmp_path: Path) -> None:
    """企业档入口必须把 correlation / 审计 / 身份三件事都挂上。"""
    from specflow.enterprise.context import correlation_id, current_identity
    from specflow.enterprise.runtime import bind_request

    settings = settings_at(tmp_path, SPECFLOW_ENTERPRISE="1")
    runtime = bind_request(settings, explicit="alice")
    try:
        assert runtime is not None
        assert correlation_id(), "入口应建立 correlation id"
        identity = current_identity()
        assert identity is not None
        assert getattr(identity, "subject", "") == "alice", identity
    finally:
        from specflow.enterprise.context import bind_audit, bind_correlation, bind_identity

        bind_identity(None)
        bind_correlation("")
        bind_audit(None)


def test_bind_request_survives_whoami_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """platform.whoami 抛异常时降级为默认身份，不能让每条 CLI 命令都崩。"""
    from specflow.enterprise.runtime import bind_request

    settings = settings_at(tmp_path, SPECFLOW_ENTERPRISE="1")

    def boom(_settings: object):
        raise PlatformError("whoami 不可用")

    monkeypatch.setattr("specflow.platforms.get_platform", boom)
    runtime = bind_request(settings)
    try:
        assert runtime is not None  # 降级但不崩
    finally:
        from specflow.enterprise.context import bind_audit, bind_correlation, bind_identity

        bind_identity(None)
        bind_correlation("")
        bind_audit(None)


def test_bind_request_skips_whoami_when_identity_already_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """已显式绑定身份时不该再问 platform.whoami——那是多一次网络往返。"""
    from specflow.enterprise.context import bind_audit, bind_correlation, bind_identity
    from specflow.enterprise.rbac import Identity
    from specflow.enterprise.runtime import bind_request

    settings = settings_at(tmp_path, SPECFLOW_ENTERPRISE="1")
    bind_identity(Identity(subject="bob", roles=("engineer",), jti="", source="cli"))
    calls: list[int] = []

    def spy(_settings: object):
        calls.append(1)
        raise PlatformError("不应被调用")

    monkeypatch.setattr("specflow.platforms.get_platform", spy)
    try:
        assert bind_request(settings) is not None
        assert calls == []
    finally:
        bind_identity(None)
        bind_correlation("")
        bind_audit(None)
