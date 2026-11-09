"""静态质量门禁：AST 语法解析 + 危险调用检测（docs/09 G6 的补齐）。

零依赖实现 lint/type 的**可判定部分**：不假装做完整类型检查，只做语法解析与
高风险调用模式识别。Verifier 在 pytest 通过后调用；发现问题会转成
`failure_items` 触发 TDD 失败回流，而不是打印一句警告就放行。

启用条件：`SPECFLOW_STATIC_CHECKS=1` 或 `PLATFORM_MODE=local`（见
`Settings.effective_static_checks`）；mock 演示默认关闭，保持原有确定性。
"""

from __future__ import annotations

import ast
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from specflow.util import rel_posix

__all__ = ["BANNED_CALLS", "SHELL_CALLS", "check_implementation"]

BANNED_CALLS = frozenset({"eval", "exec", "os.system", "compile", "__import__"})
SHELL_CALLS = frozenset(
    {
        "subprocess.run",
        "subprocess.Popen",
        "subprocess.call",
        "subprocess.check_output",
        "os.popen",
    }
)
_STATIC_ACTION = "移除动态执行/危险调用后重跑；确需使用时在 design.md 选型表中登记理由"
_SHELL_ACTION = "去掉 shell=True，改用参数列表调用，避免命令注入"


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _call_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return ""


def _truthy(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value is True


def check_implementation(project_dir: Path, files: Iterable[Path | str]) -> list[dict[str, str]]:
    """解析实现文件；返回可直接并入 Verifier.failure_items 的问题列表。"""
    root = Path(project_dir)
    issues: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in files:
        path = Path(item)
        if not path.is_absolute():
            path = root / path
        if path.suffix.lower() != ".py" or not path.is_file():
            continue
        rel = rel_posix(path, root)
        if rel in seen:
            continue
        seen.add(rel)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
        except (SyntaxError, ValueError, OSError) as exc:
            issues.append(
                {
                    "case": f"<static:{rel}>",
                    "error": f"语法解析失败：{exc}"[:500],
                    "action": _STATIC_ACTION,
                }
            )
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node.func)
            if name in BANNED_CALLS:
                issues.append(
                    {
                        "case": f"<static:{rel}:L{getattr(node, 'lineno', 0)}>",
                        "error": f"禁止动态执行调用 {name}()",
                        "action": _STATIC_ACTION,
                    }
                )
            elif name in SHELL_CALLS and any(
                keyword.arg == "shell" and _truthy(keyword.value) for keyword in node.keywords
            ):
                issues.append(
                    {
                        "case": f"<static:{rel}:L{getattr(node, 'lineno', 0)}>",
                        "error": f"{name}() 使用了 shell=True",
                        "action": _SHELL_ACTION,
                    }
                )
    return issues


def summarize(issues: Iterable[dict[str, Any]]) -> dict[str, Any]:
    items = list(issues)
    return {"enabled": True, "passed": not items, "issues": len(items)}
