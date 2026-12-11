"""版本号的三个出口必须同一口气：包常量 / pyproject / CHANGELOG 最新发布标题。

为什么值得单独一条用例：审计时发现 `v3.4.1` 的 tag 打了、`pyproject` 写了 3.4.1，
但 `specflow.__version__` 还停在 3.4.0，于是 `specflow --version` 与 `/healthz`
对外报的是一个**旧版本**。运维排障第一句话就是"你跑的是哪个版本"，这个字段说错话
比直接报错更贵——它看起来是对的。

这条用例的作用不是"再抄一遍版本号"，而是让**下一次漏改**在 CI 就红，而不是等
线上有人对着 `/healthz` 排查半小时。
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from specflow import __version__

ROOT = Path(__file__).resolve().parents[2]
CHANGELOG = ROOT / "CHANGELOG.md"


def _pyproject_version() -> str:
    with (ROOT / "pyproject.toml").open("rb") as handle:
        return str(tomllib.load(handle)["project"]["version"])


def test_package_version_matches_pyproject() -> None:
    assert __version__ == _pyproject_version(), (
        f"包内 __version__={__version__} 与 pyproject={_pyproject_version()} 不一致："
        "`specflow --version` 与 `/healthz` 会对外报旧版本"
    )


def test_changelog_has_release_section_for_current_version() -> None:
    text = CHANGELOG.read_text(encoding="utf-8")
    headings = re.findall(r"^##\s+\[(\d+\.\d+\.\d+)\]", text, flags=re.MULTILINE)
    assert headings, "CHANGELOG 里没有任何 [x.y.z] 发布标题"
    assert __version__ in headings, f"CHANGELOG 缺少 [{__version__}] 段；当前只有 {headings[:3]}"


def test_cli_version_reports_package_version(capsys) -> None:
    import pytest

    from specflow.cli import main

    # argparse 的 --version 走 SystemExit(0)：这是它的正常退出路径，不是故障
    with pytest.raises(SystemExit) as excinfo:
        main(["--version"])
    assert excinfo.value.code == 0
    assert __version__ in capsys.readouterr().out
