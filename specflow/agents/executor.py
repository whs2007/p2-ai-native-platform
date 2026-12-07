"""Executor：在任务声明范围内写实现（docs/07 §5.8）。

两种落盘方式（`files[]` 每条二选一）：

- `content`：整文件写入。新建文件只能用它；
- `patch`：unified diff（`@@ -a,b +c,d @@`），只改必要行，保留文件其余内容与格式。

为什么要有 patch：整文件重写会顺手改掉无关代码、丢掉别人的改动、放大 diff 审阅成本。
TDD 的第 2 轮开始，正确做法是"只补没过的那个分支"，不是重写整个文件。
补丁打不上就**直接失败**（`GateBlocked` + 期望/实际），不做模糊匹配——错位的补丁比没补更危险。
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from specflow.agents.base import (
    AgentContext,
    AgentResult,
    BaseAgent,
    ensure_scope,
    stack_scenario,
)
from specflow.agents.roles import assert_tool
from specflow.errors import GateBlocked
from specflow.output_schemas import OUTPUT_SCHEMAS
from specflow.patch import PatchError, apply_unified_diff, count_hunks
from specflow.util import atomic_write_text, read_text

__all__ = ["IMPL_SCHEMA", "Executor"]

IMPL_SCHEMA: Mapping[str, Any] = OUTPUT_SCHEMAS["tdd-impl"]

_SYSTEM_INSTRUCTION = (
    "你是 TDD 的 Executor。测试已经先落盘；现在只写让测试变绿的最小实现。"
    "**语言必须按上下文 stack 字段**：实现文件用 stack.source_suffix 的后缀，"
    "与测试文件同语言同包（Go 的 package 名必须等于 stack.package，不得自创）；"
    "stack.test_command 是用来验证的命令。"
    "严禁修改、删除、重命名测试文件；只写 tasks.md 任务 files[] 内的实现文件。"
    "**签名必须与 existing_files 一致**：同一函数在测试与实现里的名字、参数、返回类型"
    "必须相同；既有文件给了桩函数就沿用它的签名，不得另起一套契约。"
    "如果上下文里有 failure_items，逐条针对失败原因修复，不要重写无关代码。\n"
    "输出字段：{\"files\": [{\"path\": \"<按 stack 惯例>\", \"content\": \"...\"}]}。\n"
    "新建文件用 content；文件已存在时优先用 patch（unified diff，含 @@ -a,b +c,d @@ 行），"
    "只改必要行。content 与 patch 每条只能给一个。"
)


class Executor(BaseAgent):
    role = "executor"
    scenario = "tdd-impl"
    schema = IMPL_SCHEMA

    def build_messages(self, ctx: AgentContext) -> list[dict[str, str]]:
        return self._messages(_SYSTEM_INSTRUCTION, self._context_payload(ctx))

    # ------------------------------------------------------------------ #
    def apply(self, ctx: AgentContext) -> AgentResult:
        assert_tool("executor", "llm")
        result = self.invoke(ctx, scenario=stack_scenario(self.scenario, ctx.project_dir), round=ctx.round)
        files = result.data.get("files")
        if not isinstance(files, list) or not files:
            raise GateBlocked("Executor 未产出任何实现文件")
        return result

    def write(self, ctx: AgentContext, result: AgentResult) -> list[Path]:
        """走 C-01/C-03 范围检查后写盘，越界抛 GateBlocked。"""
        assert_tool("executor", "write_file")
        files = result.data.get("files")
        if not isinstance(files, list) or not files:
            raise GateBlocked("Executor 未产出任何实现文件")
        prepared: list[tuple[Path, str, str]] = []
        for item in files:
            if not isinstance(item, Mapping):
                raise GateBlocked("Executor 的 files[] 元素必须是 {path, content} 或 {path, patch}")
            raw_path = str(item.get("path") or "").strip()
            if not raw_path:
                raise GateBlocked("Executor 的文件缺少 path")
            rel = ensure_scope(raw_path, ctx=ctx, role="executor")
            target = ctx.project_dir / rel
            prepared.append((target, self._resolve_content(item, target, rel), rel))
        written: list[Path] = []
        for target, content, _rel in prepared:
            atomic_write_text(target, content)
            written.append(target)
        return written

    # ------------------------------------------------------------------ #
    @staticmethod
    def _resolve_content(item: Mapping[str, Any], target: Path, rel: str) -> str:
        """把 `{content}` 或 `{patch}` 解析成最终要写入的文本。"""
        content = item.get("content")
        patch = item.get("patch")
        if content is not None and patch is not None:
            raise GateBlocked(f"Executor 的文件 {rel} 同时给了 content 与 patch，只能二选一")
        if content is not None:
            if not isinstance(content, str) or not content.strip():
                raise GateBlocked(f"Executor 的文件 {rel} content 为空")
            return content
        if patch is None:
            raise GateBlocked(f"Executor 的文件 {rel} 既没有 content 也没有 patch")
        if not isinstance(patch, str) or not patch.strip():
            raise GateBlocked(f"Executor 的文件 {rel} patch 为空")
        if not target.exists():
            raise GateBlocked(f"Executor 的补丁目标不存在：{rel}（新建文件请用 content 整文件写入）")
        try:
            applied = apply_unified_diff(read_text(target), patch)
        except PatchError as exc:
            raise GateBlocked(
                f"Executor 的补丁无法应用：{rel}（{count_hunks(patch)} 个 hunk）——{exc}。"
                "请修正补丁上下文，或改用 content 整文件写入。"
            ) from exc
        if not applied.text.strip():
            raise GateBlocked(f"Executor 的补丁会把 {rel} 改成空文件，已拒绝")
        return applied.text
