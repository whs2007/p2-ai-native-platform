"""RBAC 权限矩阵 + 令牌生命周期（jti 撤销 / kid 密钥轮换）。

角色分层：viewer < developer < gate-approver < admin。
权限判定是纯函数，撤销/轮换状态落盘，跨进程可见；权限拒绝与放行都写审计。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from specflow.errors import SpecflowError
from specflow.util import atomic_write_text, now_iso

__all__ = [
    "ALL_PERMISSIONS",
    "ROLE_PERMISSIONS",
    "Identity",
    "PermissionDenied",
    "Policy",
    "TokenRegistry",
]

#: 撤销名单上限：超过后淘汰最老的条目，避免只增不减（审计 P2）。
#: 注意：淘汰是显式的容量治理，不是 TTL 自动解禁；记录数会写入 snapshot 便于审计。
MAX_REVOCATIONS = 10_000

_READ = frozenset({"stage:read", "artifact:read", "audit:read", "org:read", "job:read"})
_WRITE = _READ | frozenset({"stage:run", "artifact:write", "platform:call", "job:trigger"})
_APPROVE = _WRITE | frozenset({"gate:approve", "gate:review", "org:publish", "org:resolve"})
_ADMIN = _APPROVE | frozenset(
    {"identity:issue", "identity:revoke", "identity:rotate", "audit:verify", "enterprise:config"}
)

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "viewer": frozenset(_READ),
    "developer": frozenset(_WRITE),
    "gate-approver": frozenset(_APPROVE),
    "admin": frozenset(_ADMIN),
}
ALL_PERMISSIONS: frozenset[str] = frozenset(_ADMIN)


class PermissionDenied(SpecflowError):
    """身份未认证或权限不足：硬阻断，退出码 2。"""

    exit_code = 2


@dataclass(frozen=True)
class Identity:
    subject: str
    roles: tuple[str, ...] = ()
    jti: str = ""
    source: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "subject": self.subject,
            "roles": list(self.roles),
            "jti": self.jti,
            "source": self.source,
        }


class Policy:
    """角色 → 权限；未知角色不获得任何额外权限。"""

    def permissions(self, identity: Identity | None) -> frozenset[str]:
        if identity is None:
            return frozenset()
        result: set[str] = set()
        for role in identity.roles:
            result.update(ROLE_PERMISSIONS.get(str(role).strip().lower(), frozenset()))
        return frozenset(result)

    def allows(self, identity: Identity | None, permission: str) -> bool:
        return permission in self.permissions(identity)

    def authorize(
        self,
        identity: Identity | None,
        permission: str,
        *,
        resource: str = "",
        audit: Any = None,
        correlation_id: str = "",
    ) -> None:
        subject = identity.subject if identity else "（未认证）"
        roles = list(identity.roles) if identity else []
        allowed = self.allows(identity, permission)
        if audit is not None:
            audit.emit(
                action="rbac.authorize",
                outcome="ok" if allowed else "denied",
                actor=subject,
                roles=roles,
                resource=resource,
                detail={"permission": permission},
                correlation_id=correlation_id,
            )
        if not allowed:
            raise PermissionDenied(
                f"权限不足：{subject}（角色 {roles or ['无']}）不能执行 {permission} → {resource or '—'}",
                hint=f"需要 {permission} 权限（gate-approver 或 admin）；可用 specflow auth issue --role 调整角色",
            )


class TokenRegistry:
    """令牌元数据：多 kid 密钥表、active kid、jti 撤销名单。

    `bootstrap()` 把 v2.0 的 `identity.key` 纳管为第一个 kid；`rotate()` 追加
    新密钥但保留旧密钥，因此轮换后旧令牌仍可验签、被撤销的 jti 仍不可放行。
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        data.setdefault("active_kid", "")
        data.setdefault("keys", {})
        data.setdefault("revoked", {})
        return data

    def _save(self, data: Mapping[str, Any]) -> None:
        atomic_write_text(self.path, json.dumps(dict(data), ensure_ascii=False, indent=2) + "\n")
        try:  # tokens.json 内含签名密钥，POSIX 上仅本人可读
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    @staticmethod
    def _encode(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).decode("ascii")

    @staticmethod
    def _decode(text: str) -> bytes:
        return base64.urlsafe_b64decode(str(text).encode("ascii"))

    @staticmethod
    def _kid(raw: bytes) -> str:
        return "k-" + hashlib.sha256(raw).hexdigest()[:10]

    def bootstrap(self, legacy_secret: bytes | str) -> str:
        data = self._load()
        if data["active_kid"] and data["keys"].get(data["active_kid"]):
            return str(data["active_kid"])
        raw = legacy_secret if isinstance(legacy_secret, bytes) else str(legacy_secret).encode("utf-8")
        kid = self._kid(raw)
        data["keys"][kid] = self._encode(raw)
        data["active_kid"] = kid
        data["bootstrapped_at"] = now_iso()
        self._save(data)
        return kid

    def active(self) -> tuple[str, bytes]:
        self.bootstrap(os.urandom(32))
        data = self._load()
        kid = str(data["active_kid"])
        return kid, self._decode(data["keys"][kid])

    def secrets(self) -> dict[str, bytes]:
        data = self._load()
        return {str(kid): self._decode(value) for kid, value in dict(data["keys"]).items()}

    def rotate(self) -> str:
        data = self._load()
        self.bootstrap(os.urandom(32))
        data = self._load()
        raw = os.urandom(32)
        kid = self._kid(raw)
        data["keys"][kid] = self._encode(raw)
        previous = data["active_kid"]
        data["active_kid"] = kid
        data["previous_kid"] = previous
        data["rotated_at"] = now_iso()
        self._save(data)
        return kid

    @staticmethod
    def new_jti() -> str:
        return "jti-" + uuid.uuid4().hex[:16]

    def revoke(self, jti: str, *, by: str = "", reason: str = "") -> dict[str, Any]:
        key = str(jti or "").strip()
        if not key:
            raise SpecflowError("撤销失败：jti 不能为空")
        data = self._load()
        record = {
            "jti": key,
            "revoked_at": now_iso(),
            "revoked_at_epoch": time.time(),
            "revoked_by": str(by or "system"),
            "reason": str(reason or "未说明"),
        }
        data["revoked"][key] = record
        removed = self._prune_revoked(data, MAX_REVOCATIONS)
        if removed:
            data["revoked_pruned"] = int(data.get("revoked_pruned") or 0) + removed
        self._save(data)
        return record

    @staticmethod
    def _prune_revoked(data: dict[str, Any], keep: int) -> int:
        """容量治理：超出上限时淘汰最老撤销记录，返回淘汰条数。"""
        revoked = data.get("revoked")
        if not isinstance(revoked, dict) or len(revoked) <= keep:
            return 0
        ordered = sorted(
            revoked.items(),
            key=lambda item: float((item[1] or {}).get("revoked_at_epoch") or 0),
        )
        stale = [key for key, _ in ordered[: len(revoked) - keep]]
        for key in stale:
            revoked.pop(key, None)
        return len(stale)

    def prune_revocations(self, *, keep: int = MAX_REVOCATIONS) -> int:
        """运维显式压缩撤销名单；返回淘汰条数（不会自动解禁，仅释放容量）。"""
        data = self._load()
        removed = self._prune_revoked(data, max(1, int(keep)))
        if removed:
            data["revoked_pruned"] = int(data.get("revoked_pruned") or 0) + removed
            self._save(data)
        return removed

    def is_revoked(self, jti: str) -> bool:
        return str(jti or "") in self._load()["revoked"]

    def revocations(self) -> list[dict[str, Any]]:
        return list(self._load()["revoked"].values())

    def snapshot(self) -> dict[str, Any]:
        data = self._load()
        return {
            "active_kid": data.get("active_kid", ""),
            "previous_kid": data.get("previous_kid", ""),
            "key_count": len(data["keys"]),
            "revoked_count": len(data["revoked"]),
            "revoked_pruned": int(data.get("revoked_pruned") or 0),
            "max_revocations": MAX_REVOCATIONS,
            "rotated_at": data.get("rotated_at", ""),
            "path": str(self.path),
        }
