"""文档一致性：正文里的 ADR 篇数必须与磁盘一致（check_docs.check_adr_count_claims）。

原项目踩过的坑：README 一处写 20 篇、另一处写 21 篇，索引里其实是 21 篇——
链接和索引都对得上，只有人读的散文数字漂了。这里把它变成会失败的检查。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_MODULE_PATH = Path(__file__).resolve().parents[2] / "scripts" / "check_docs.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("check_docs", _MODULE_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_docs"] = module
    spec.loader.exec_module(module)
    return module


def _make_repo(root: Path, *, adr_count: int, readme: str) -> Path:
    adr_dir = root / "docs" / "adr"
    adr_dir.mkdir(parents=True)
    for i in range(1, adr_count + 1):
        (adr_dir / f"{i:03d}-决策{i}.md").write_text("# x\n", encoding="utf-8")
    (root / "README.md").write_text(readme, encoding="utf-8")
    return root


def test_correct_count_passes(tmp_path: Path) -> None:
    module = _load_module()
    root = _make_repo(tmp_path, adr_count=3, readme="共 3 篇 ADR。\n")
    assert module.check_adr_count_claims(root) == []


def test_stale_count_is_reported(tmp_path: Path) -> None:
    module = _load_module()
    root = _make_repo(
        tmp_path,
        adr_count=3,
        readme="决策可追溯：27 篇 ADR。\n\n## 目录\n└─ adr/ # 20 篇架构决策记录\n",
    )
    problems = module.check_adr_count_claims(root)
    assert len(problems) == 2, problems
    assert all("实际 3 篇 ADR" in item for item in problems)


def test_docs_prose_is_checked_too(tmp_path: Path) -> None:
    module = _load_module()
    root = _make_repo(tmp_path, adr_count=2, readme="2 篇 ADR。\n")
    doc = root / "docs" / "09-测试计划.md"
    doc.write_text("索引里其实有 5 篇决策。\n", encoding="utf-8")
    problems = module.check_adr_count_claims(root)
    assert problems and "09-测试计划.md" in problems[0]


def test_hardcoded_current_scale_is_reported(tmp_path: Path) -> None:
    """「当前基线：626 个用例」这种写法下一个迭代就变成假话，必须报错。"""
    module = _load_module()
    root = _make_repo(tmp_path, adr_count=1, readme="共 1 篇 ADR。\n")
    doc = root / "docs" / "05-里程碑.md"
    doc.write_text(
        "> **当前基线（2026-11-09）**：收集 626 个用例。\n> 历史快照（2026-11-01）：378 passed。\n",
        encoding="utf-8",
    )
    problems = module.check_scale_claims(root)
    # 只报第一行；第二行带日期、标明是历史快照，不该被报
    assert len(problems) == 1, problems
    assert "05-里程碑.md:1" in problems[0]


def test_dated_snapshot_and_pointer_are_allowed(tmp_path: Path) -> None:
    """给日期标明是快照、或指向 CI / 命令，都不算写死。"""
    module = _load_module()
    root = _make_repo(tmp_path, adr_count=1, readme="共 1 篇 ADR。\n")
    (root / "docs" / "09-测试.md").write_text(
        "> 历史快照（2026-10-30）：378 passed。\n> 今天的规模见 CI 或 `pytest --collect-only`。\n",
        encoding="utf-8",
    )
    assert module.check_scale_claims(root) == []
