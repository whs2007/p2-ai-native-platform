"""统一执行网关：策略检查 → 资源限制 → 可选容器隔离。

所有 verifier / pipeline 的子进程调用必须经由此处，保证治理不只管命令文本，
也管“执行本身”。默认 `local` 档零依赖；`container` 档需要本机有 docker。
"""

from specflow.execution.gateway import (
    ExecutionGateway,
    ExecutionPolicy,
    ExecutionRequest,
    ExecutionResult,
    GatewayDenied,
)
from specflow.execution.runners import TestRunner, TestRunOutcome, TestStack

__all__ = [
    "ExecutionGateway",
    "ExecutionPolicy",
    "ExecutionRequest",
    "ExecutionResult",
    "GatewayDenied",
    "TestRunOutcome",
    "TestRunner",
    "TestStack",
]
