"""统一 diff（unified diff）应用器：零依赖、只做一件事——把补丁打到文本上。

为什么自己写而不是引三方库：项目的默认档是零运行时依赖（ADR-001），
而 Executor 的"最小改动"能力不该以增加依赖为代价。这里只支持 unified 格式的
`@@ -a,b +c,d @@` 块（git diff / `diff -u` 的输出主体），不处理二进制、rename、
mode 变更——遇到就抛 `PatchError`，让调用方退回整文件写入，而不是猜。

原则：**宁可失败，不可猜**。上下文对不上就报错并给出期望/实际，绝不"尽力匹配"。
错位的补丁比没打补丁危险得多。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = ["PatchError", "PatchResult", "apply_unified_diff", "count_hunks"]

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_FILE_HEADER_RE = re.compile(r"^(?:---|\+\+\+) ")
_NO_NEWLINE = "\\ No newline at end of file"


class PatchError(ValueError):
    """补丁无法安全应用（格式错误 / 上下文不匹配 / 目标文件缺失）。"""


@dataclass(frozen=True)
class PatchResult:
    text: str
    added: int
    removed: int


def count_hunks(diff_text: str) -> int:
    """补丁里包含多少个 hunk（用于诊断与日志）。"""
    return sum(1 for line in diff_text.splitlines() if _HUNK_RE.match(line))


def _strip_headers(lines: list[str]) -> list[str]:
    """去掉 `diff --git` / `index` / `---` / `+++` 头，只留 hunk 及之后。"""
    for index, line in enumerate(lines):
        if _HUNK_RE.match(line):
            return lines[index:]
    if any(_FILE_HEADER_RE.match(line) for line in lines):
        raise PatchError("补丁只有文件头没有 hunk：请给出 @@ -a,b +c,d @@ 形式的修改块")
    raise PatchError("补丁中未找到 @@ 行，无法定位修改位置")


def _split_keep_ends(text: str) -> list[str]:
    """按行切分并保留行尾，保证拼接后原样还原（含 CRLF 与末尾无换行）。"""
    if not text:
        return []
    return text.splitlines(keepends=True)


def apply_unified_diff(original: str, diff_text: str) -> PatchResult:
    """把 unified diff 应用到 `original`，返回新文本与增删行数。

    不做模糊匹配：上下文行必须逐行相等（忽略行尾 CR 差异），否则抛 `PatchError`。
    """
    if not diff_text or not diff_text.strip():
        raise PatchError("补丁为空")

    lines = diff_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    hunks = _strip_headers(lines)
    source = _split_keep_ends(original)
    # 统一成 LF 比较，应用完再按原文风格还原
    newline_hint = "\r\n" if "\r\n" in original else "\n"
    source_lines = [line.rstrip("\n").rstrip("\r") for line in source]

    out: list[str] = []
    cursor = 0  # 已消费到的原文行号（0-based）
    added = removed = 0
    index = 0
    while index < len(hunks):
        header = _HUNK_RE.match(hunks[index])
        if header is None:
            index += 1
            continue
        old_start = int(header.group(1))
        old_count = int(header.group(2)) if header.group(2) is not None else 1
        index += 1

        # old_start 是 1-based；count=0 表示"在该行之前插入"
        start = old_start - 1 if old_count > 0 else old_start
        if start < cursor or start > len(source_lines):
            raise PatchError(f"hunk 起始位置越界：@@ -{old_start} 对 {len(source_lines)} 行原文")
        out.extend(source_lines[cursor:start])
        cursor = start

        body_old = 0
        while index < len(hunks) and not _HUNK_RE.match(hunks[index]):
            line = hunks[index]
            index += 1
            if not line:
                continue
            if line.startswith(_NO_NEWLINE):
                continue
            tag, text = line[0], line[1:]
            if tag == " ":
                if cursor >= len(source_lines) or source_lines[cursor] != text:
                    raise PatchError(
                        f"上下文不匹配（原文第 {cursor + 1} 行）：期望 {text!r}，"
                        f"实际 {source_lines[cursor] if cursor < len(source_lines) else '<文件已结束>'!r}"
                    )
                out.append(text)
                cursor += 1
                body_old += 1
            elif tag == "-":
                if cursor >= len(source_lines) or source_lines[cursor] != text:
                    raise PatchError(
                        f"删除行不匹配（原文第 {cursor + 1} 行）：期望 {text!r}，"
                        f"实际 {source_lines[cursor] if cursor < len(source_lines) else '<文件已结束>'!r}"
                    )
                cursor += 1
                body_old += 1
                removed += 1
            elif tag == "+":
                out.append(text)
                added += 1
            else:
                raise PatchError(f"无法识别的 hunk 行前缀：{line[:1]!r}（{line[:40]!r}）")

        if old_count and body_old != old_count:
            raise PatchError(f"hunk 行数不符：声明 {old_count} 行，实际 {body_old} 行")

    out.extend(source_lines[cursor:])
    text = newline_hint.join(out)
    if original.endswith(("\n", "\r\n")) or newline_hint == "\r\n":
        text += newline_hint
    return PatchResult(text=text, added=added, removed=removed)
