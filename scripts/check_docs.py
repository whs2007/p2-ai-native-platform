#!/usr/bin/env python3
"""文档一致性校验：把「文档里的链接与索引」变成可失败的检查。

校验三件事：

1. **相对链接可达**：`docs/`、`README.md` 里所有相对链接指向的文件必须存在
   （外链、`#anchor`、`mailto:` 跳过）；
2. **ADR 索引与文件一一对应**：索引里列出的每篇 ADR 文件都要存在，
   目录里每篇 ADR 文件也都要出现在索引里（避免「写了但没人找得到」）；
3. **不链接被忽略的文件**：`.gitignore` 排除的文档（个人学习资料）不能出现在公开文档的链接里，
   否则别人 clone 下来就是死链。

用法::

    python scripts/check_docs.py              # 校验全部
    python scripts/check_docs.py --verbose    # 打印每条链接

退出码：0 通过，1 有问题。
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from collections.abc import Iterable, Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
ADR_FILE_RE = re.compile(r"^\d{3}-.+\.md$")

#: 公开仓库里不存在的文档（.gitignore 排除的个人学习资料）。公开文档不得链接它们。
IGNORED_DOCS = (
    "06-演示脚本.md",
    "12-能力对齐与升级说明.md",
    "13-企业级工程加固.md",
    "14-架构全景与流程导览.md",
    "15-阶段契约一致性加固记录.md",
)


def iter_markdown_files() -> Iterable[Path]:
    yield REPO_ROOT / "README.md"
    yield from sorted((REPO_ROOT / "docs").rglob("*.md"))
    for name in ("CONTRIBUTING.md", "SECURITY.md", "CHANGELOG.md"):
        candidate = REPO_ROOT / name
        if candidate.is_file():
            yield candidate


def relative_links(text: str) -> list[str]:
    links: list[str] = []
    for raw in LINK_RE.findall(text):
        target = raw.strip()
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        target = target.split("#", 1)[0]
        if target:
            links.append(target)
    return links


def check_links(verbose: bool) -> list[str]:
    problems: list[str] = []
    for path in iter_markdown_files():
        if not path.is_file():
            continue
        # 本地学习文档本身不进仓库，它内部的互链对公开仓库没有影响，跳过。
        if path.name in IGNORED_DOCS:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        shown = path.relative_to(REPO_ROOT)
        for target in relative_links(text):
            resolved = (path.parent / target).resolve()
            if verbose:
                print(f"  link {shown} -> {target}")
            if not resolved.exists():
                problems.append(f"{shown}: 链接目标不存在 -> {target}")
                continue
            for ignored in IGNORED_DOCS:
                if resolved.name == ignored:
                    problems.append(
                        f"{shown}: 链接到未公开的学习文档 -> {target}"
                        "（该文件被 .gitignore 排除，clone 后是死链）"
                    )
    return problems


def check_adr_index() -> list[str]:
    problems: list[str] = []
    adr_dir = REPO_ROOT / "docs" / "adr"
    index = adr_dir / "README.md"
    if not adr_dir.is_dir():
        return ["docs/adr 目录不存在"]
    if not index.is_file():
        return ["docs/adr/README.md 索引不存在"]

    on_disk = {path.name for path in adr_dir.iterdir() if ADR_FILE_RE.match(path.name)}
    indexed: set[str] = set()
    for target in relative_links(index.read_text(encoding="utf-8")):
        name = Path(target).name
        if ADR_FILE_RE.match(name):
            indexed.add(name)

    for missing in sorted(indexed - on_disk):
        problems.append(f"docs/adr/README.md: 索引中的 ADR 文件不存在 -> {missing}")
    for orphan in sorted(on_disk - indexed):
        problems.append(f"docs/adr/{orphan}: ADR 未登记到 README.md 索引")
    return problems


def check_adr_numbering() -> list[str]:
    """编号必须从 001 连续，跳号以后很难说清「是不是漏了」。"""
    adr_dir = REPO_ROOT / "docs" / "adr"
    if not adr_dir.is_dir():
        return []
    numbers = sorted(int(path.name[:3]) for path in adr_dir.iterdir() if ADR_FILE_RE.match(path.name))
    if not numbers:
        return ["docs/adr 下没有任何 ADR 文件"]
    expected = list(range(1, len(numbers) + 1))
    if numbers != expected:
        return [f"ADR 编号不连续：实际 {numbers}，期望 {expected}"]
    return []


def check_release_version() -> list[str]:
    """pyproject 的 version 必须与 specflow.__version__ 一致（发布脚本依赖这一点）。"""
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    declared = str(pyproject["project"]["version"])
    sys.path.insert(0, str(REPO_ROOT))
    import specflow

    installed = specflow.__version__
    if declared != installed:
        return [f"版本不一致：pyproject={declared}, specflow.__version__={installed}"]
    return []


#: 正文里对 ADR 篇数的自然语言声明，如「28 篇 ADR」「28 篇架构决策记录」「28 篇决策」。
#: 原项目踩过的坑：README 一处写 20 篇、另一处写 21 篇，索引里其实是 21 篇；
#: 链接与索引都对得上，只有人读的散文数字漂了，所以这里单列一条检查。
ADR_COUNT_RE = re.compile(r"(\d+)\s*篇\s*(?:ADR|架构决策记录|决策)")
#: 「当前 + 规模词」等于承诺一个会立刻过期的数字。要么指向 CI / 命令，要么写日期标明是快照。
SCALE_CLAIM_RE = re.compile(r"当前(?:基线|规模|收集|用例数)")


def check_adr_count_claims(root: Path | None = None) -> list[str]:
    """正文里写的 ADR 篇数必须等于磁盘上的实际篇数（索引 README 除外）。"""
    base = Path(root) if root is not None else REPO_ROOT
    adr_dir = base / "docs" / "adr"
    if not adr_dir.is_dir():
        return []
    actual = len([p for p in adr_dir.iterdir() if ADR_FILE_RE.match(p.name)])
    problems: list[str] = []
    targets = [base / "README.md", *(sorted((base / "docs").glob("*.md")))]
    for path in targets:
        if not path.is_file():
            continue
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for match in ADR_COUNT_RE.finditer(line):
                claimed = int(match.group(1))
                if claimed != actual:
                    rel = path.relative_to(base).as_posix()
                    problems.append(f"{rel}:{lineno} 写「{match.group(0)}」，实际 {actual} 篇 ADR")
    return problems


def check_scale_claims(root: Path | None = None) -> list[str]:
    """「当前规模」类声明不许把数字写死。

    用例数、源码行数、测试行数每个迭代都变。写成「当前基线：626 个用例」的结果是
    文档在下一个迭代就变成假话（ADR 篇数已经踩过一次，所以有了 check_adr_count_claims）。
    需要规模就指向 CI 或 `pytest --collect-only`；要留证据就给日期，标明是历史快照。
    """
    base = Path(root) if root is not None else REPO_ROOT
    problems: list[str] = []
    targets = [base / "README.md", *(sorted((base / "docs").glob("*.md")))]
    for path in targets:
        if not path.is_file():
            continue
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            match = SCALE_CLAIM_RE.search(line)
            if match:
                rel = path.relative_to(base).as_posix()
                problems.append(
                    f"{rel}:{lineno} 把规模写死（「{match.group(0)}」）；"
                    "改为指向 CI / `pytest --collect-only`，或给日期标明是历史快照"
                )
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校验文档链接与 ADR 索引一致性")
    parser.add_argument("--verbose", action="store_true", help="打印每条被检查的链接")
    parser.add_argument("--release", action="store_true", help="附带校验 pyproject 与包内版本一致")
    args = parser.parse_args(argv)

    problems: list[str] = []
    problems += check_links(args.verbose)
    problems += check_adr_index()
    problems += check_adr_numbering()
    problems += check_adr_count_claims()
    problems += check_scale_claims()
    if args.release:
        problems += check_release_version()

    if problems:
        print(f"[FAIL] 发现 {len(problems)} 个文档一致性问题：", file=sys.stderr)
        for item in problems:
            print(f"  - {item}", file=sys.stderr)
        return 1

    adr_count = len([p for p in (REPO_ROOT / "docs" / "adr").iterdir() if ADR_FILE_RE.match(p.name)])
    print(f"[OK] 文档链接全部可达；ADR 索引完整且编号连续（{adr_count} 篇）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
