"""企业级工程能力层（v3.0，可选启用，零运行时依赖）。

`SPECFLOW_ENTERPRISE=1` 打开；单独开审计用 `SPECFLOW_AUDIT=1`。
- `audit.py`：防篡改 hash-chain 审计链
- `rbac.py`：角色权限矩阵、jti 撤销、kid 密钥轮换
- `resilience.py`：重试 / 熔断 / 幂等 / 软超时 / 调用审计（平台透明代理）
- `jobs.py`：CI 作业状态机（迁移校验、取消、超时、重放）
- `runtime.py`：组合门面与请求上下文绑定

边界：这些是**生产级工程属性**，不等于接入真实企业内网 / IdP / CI 服务。
"""

from __future__ import annotations

from specflow.enterprise.audit import AuditContention, AuditLog
from specflow.enterprise.jobs import JobStore
from specflow.enterprise.rbac import Identity, PermissionDenied, Policy, TokenRegistry
from specflow.enterprise.resilience import CircuitBreaker, IdempotencyStore, ResilientPlatform
from specflow.enterprise.runtime import EnterpriseRuntime, bind_request, get_runtime, maybe_runtime

__all__ = [
    "AuditContention",
    "AuditLog",
    "CircuitBreaker",
    "EnterpriseRuntime",
    "IdempotencyStore",
    "Identity",
    "JobStore",
    "PermissionDenied",
    "Policy",
    "ResilientPlatform",
    "TokenRegistry",
    "bind_request",
    "get_runtime",
    "maybe_runtime",
]
