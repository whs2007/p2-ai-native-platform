"""LLM 适配层入口：`get_llm(settings)` + 测试注入点（docs/07 §5.7）。"""

from __future__ import annotations

from typing import Any

from specflow.config import Settings
from specflow.llm.base import LLMClient, LLMResult
from specflow.llm.mock import MockLLM
from specflow.llm.openai_compat import OpenAICompatClient

__all__ = [
    "LLMClient",
    "LLMResult",
    "MockLLM",
    "OpenAICompatClient",
    "get_llm",
    "reset_llm",
    "set_llm_for_tests",
]

_OVERRIDE: Any | None = None


def get_llm(settings: Settings) -> LLMClient:
    """按 `settings.effective_llm_mode` 返回 live 或 mock 客户端。

    live 只代表「配置为 live」；本机无 API Key 时 `auto` 仍会解析为 mock。
    测试可用 `set_llm_for_tests` 注入任意实现，`reset_llm` 清除。

    返回的客户端外层包着 `CostGuard`（成本计量 + 调用前预算闸）——这是全项目
    **唯一的 LLM 出口**，记账放在这里就不会漏；`SPECFLOW_COST=0` 可关掉。
    测试注入的替身不包 Guard：单测关心调用次数，不该被记账逻辑干扰。
    """
    if _OVERRIDE is not None:
        return _OVERRIDE
    mode = settings.effective_llm_mode
    client: LLMClient = OpenAICompatClient(settings) if mode == "live" else MockLLM(settings)
    if not getattr(settings, "cost_enabled", True):
        return client
    from specflow.costs import CostGuard

    return CostGuard(client, settings)


def set_llm_for_tests(client: LLMClient | None) -> None:
    """测试专用：注入/清除全局 LLM 替身。"""
    global _OVERRIDE
    _OVERRIDE = client


def reset_llm() -> None:
    """测试专用：恢复按配置构造。"""
    set_llm_for_tests(None)
