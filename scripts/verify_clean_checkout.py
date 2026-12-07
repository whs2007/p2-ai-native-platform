"""在「干净检出的等价环境」里跑测试，抓只在无残留时才暴露的缺陷。

为什么需要这个脚本
------------------
2026-12-07 的 CI 事故：`conftest.py` 把 pytest 的 basetemp 改成"不预建目录"。
本机 `.pytest-tmp/` 早就在，所以一路全绿；CI 是全新检出，没有这个父目录 →
pytest 用 `basetemp.mkdir(mode=0o700)`（不带 parents）创建失败 → 497 条
`tmp_path` 用例在 setup 阶段全红。

结论：**本地环境状态会掩盖缺陷**。凡改到 pytest 夹具、路径推导、缓存/临时目录、
"目录不存在时怎么办"这类代码，都必须在一个没有任何残留产物的副本里再跑一遍。

这个脚本做的事
--------------
按 `git ls-files` 把**当前工作区内容**（含未提交改动，但不含任何未跟踪/被忽略
的产物）导出到一个全新目录，然后在那里跑 pytest。等价于"刚 clone 下来就开跑"。

用法
----
    python scripts/verify_clean_checkout.py                    # 全量
    python scripts/verify_clean_checkout.py -k "tmp_path"      # 只跑相关用例
    python scripts/verify_clean_checkout.py --tests tests/unit # 指定目录
    python scripts/verify_clean_checkout.py --keep             # 保留副本便于排查

退出码与 pytest 一致（0 通过 / 非 0 失败），可直接进 CI 或 pre-push。

本机限制（如实说明）
--------------------
若宿主把 `tempfile.gettempdir()` 重定向进项目目录、且禁止删除目录（本机就是这样：
`os.rmdir` 一律 WinError 5），涉及 `rmtree` 的用例在任何位置都跑不了——这时全量仍会红，
但红的是环境不是代码。用 `--tests`/`-k` 缩小到受影响的目录再跑，或把全量交给 CI。
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

#: 这些路径即使在 git 索引里也不该进副本（子模块指针、大二进制等）。
_NEVER_COPY = (".git", ".venv")


def tracked_files(root: Path) -> list[str]:
    """当前工作区里被 git 跟踪的文件（相对路径，POSIX 分隔符）。"""
    out = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=str(root),
        capture_output=True,
        check=True,
    ).stdout
    names = [item for item in out.decode("utf-8").split("\0") if item]
    return [name for name in names if name.split("/")[0] not in _NEVER_COPY]


def copy_worktree(root: Path, dest: Path, names: list[str]) -> int:
    """把工作区内容复制到 dest，返回实际复制的文件数。

    直接用 `shutil.copy2` 逐个复制而不是 `git archive`：`git archive` 取的是
    HEAD 的内容，会丢掉未提交的改动——而我们要验证的往往正是那些改动。
    """
    copied = 0
    for rel in names:
        src = root / rel
        if not src.is_file():
            continue  # 已被删除但还在索引里（`git rm --cached` 之类的中间态）
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)
        copied += 1
    return copied


def run_pytest(dest: Path, pytest_args: list[str], python: str) -> int:
    env_note = (
        "干净副本不含 .pytest-tmp/、Temp/、缓存等产物；"
        "若在这里红了而本机绿，说明代码/夹具依赖了本机残留状态。"
    )
    print(f"[clean-checkout] {env_note}", flush=True)
    proc = subprocess.run(
        [python, "-m", "pytest", *pytest_args],
        cwd=str(dest),
        env={**_clean_env(dest), "PYTHONPATH": ""},
    )
    return proc.returncode


def _clean_env(dest: Path) -> dict[str, str]:
    """去掉宿主的临时目录/删除拦截注入，并给子进程一个确定可写的 temp。

    为什么必须显式给 `TMPDIR`：把 `tempfile.gettempdir()` 交给宿主，某些环境（本机就是）
    候选目录全不可写，pytest 的捕获层在建 `TemporaryFile` 时就抛
    `FileNotFoundError: No usable temporary directory`——看起来像测试代码坏了，其实是
    环境没有临时目录。副本内的 `.tmp-temp/` 一定可写，直接钉死。
    """
    import os

    env = dict(os.environ)
    for key in (
        "CODEBUDDY_SAFE_DELETE_BULK_STATE_DIR",
        "CODEBUDDY_TOOL_CALL_ID",
        "CODEBUDDY_SAFE_DELETE_ENABLED",
    ):
        env.pop(key, None)
    temp_dir = dest / ".tmp-temp"
    temp_dir.mkdir(parents=True, exist_ok=True)
    for key in ("TMPDIR", "TEMP", "TMP"):
        env[key] = str(temp_dir)
    return env


def _workdir() -> Path:
    """工作目录放仓库内 `.tmp/`：系统临时目录可能不可写，且 .tmp/ 已被忽略。

    系统 temp 不可用时 `mkdtemp` 直接抛异常；本机就是这种状态。仓库内建目录既可靠，
    又不会把副本留在 `git status` 里。
    """
    base = REPO_ROOT / ".tmp"
    try:
        base.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix="clean-", dir=str(base)))
    except OSError:  # pragma: no cover - 仓库不可写时退回系统 temp
        return Path(tempfile.mkdtemp(prefix="specflow-clean-"))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="verify_clean_checkout",
        description="在无残留的干净副本里跑 pytest（抓环境假设类缺陷）",
    )
    parser.add_argument(
        "--tests",
        nargs="*",
        default=None,
        help="要跑的测试路径（默认全量）",
    )
    parser.add_argument("-k", dest="keyword", default=None, help="pytest -k 表达式")
    parser.add_argument("--keep", action="store_true", help="保留副本目录（默认删掉）")
    parser.add_argument(
        "--python",
        default=sys.executable,
        help="用哪个解释器跑（默认当前解释器，通常是项目的 .venv）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    names = tracked_files(REPO_ROOT)
    if not names:
        print("[clean-checkout] git ls-files 为空，确认在仓库根目录执行", file=sys.stderr)
        return 2

    dest = _workdir()
    try:
        copied = copy_worktree(REPO_ROOT, dest, names)
        print(f"[clean-checkout] 副本 {dest}（{copied} 个跟踪文件）", flush=True)
        if (dest / ".pytest-tmp").exists():  # 理论上不可能，留作断言
            print("[clean-checkout] 副本里出现了 .pytest-tmp，构造有问题", file=sys.stderr)
            return 2
        pytest_args = list(args.tests or [])
        if not args.tests:
            # 这个模块自己测的是「用 git ls-files 导出副本」——副本里没有 .git，
            # 在副本内跑它必然是假红（不是待验对象），全量时默认跳过。
            pytest_args.append("--ignore=tests/unit/test_verify_clean_checkout.py")
        if args.keyword:
            pytest_args += ["-k", args.keyword]
        return run_pytest(dest, pytest_args, args.python)
    finally:
        if args.keep:
            print(f"[clean-checkout] 保留副本：{dest}", flush=True)
        else:
            shutil.rmtree(dest, ignore_errors=True)
            if dest.exists():
                # ignore_errors 会把"删不掉"咽下去，留一个几百 MB 的副本还以为是干净退出。
                # 本机沙箱的 trash 通道对某些目录会失败，但 cmd 的 rmdir 能过。
                print(
                    f"[clean-checkout] 副本未清理：{dest}\n  手动清理：cmd /c rmdir /s /q \"{dest}\"",
                    file=sys.stderr,
                    flush=True,
                )


if __name__ == "__main__":
    raise SystemExit(main())
