"""断网验证：把「离线可跑」从声明变成一条命令的证明（G7 流程化）。

原理：往 PYTHONPATH 插入一个临时 sitecustomize，任何由 demo 派生的
Python 子进程（包括 TDD 回流里的 pytest）启动时都会先装上网络守卫——
socket.create_connection / socket.getaddrinfo 对非本机地址一律拒绝，
并把尝试记入报告文件。demo 全流程跑完且零外部网络尝试才算 PASS。

本机回环（127.0.0.1 / localhost / ::1）不拦，因此 ``--platform local``
（staging RPC 打到本地 stub 服务）也能在守卫下验证。

用法（在项目根执行）：
    python scripts/verify_offline.py
    python scripts/verify_offline.py --platform local --enterprise
    python scripts/verify_offline.py --keep      # 保留现场便于排查

退出码：0 = 全流程离线通过；1 = 检出网络尝试或流程失败。
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# sitecustomize 模板：随 PYTHONPATH 进入每个子进程，导入即生效。
# 守卫覆盖 create_connection 与 getaddrinfo——urllib / http.client 的
# 全部外联都经这两处；本机回环放行，非本机地址拒绝并记账。
_GUARD_TEMPLATE = '''\
"""specflow 断网守卫（由 scripts/verify_offline.py 注入，勿手改）。"""
import os as _os
import socket as _socket
import time as _time

_REPORT = _os.environ.get("SPECFLOW_OFFLINE_GUARD_REPORT")
_LOOPBACK = {"localhost", "127.0.0.1", "::1", "0.0.0.0", ""}


def _record(op, host):
    if _REPORT:
        with open(_REPORT, "a", encoding="utf-8") as _f:
            _f.write("%s\\t%s\\t%s\\n" % (_time.time(), op, host))


def _deny(op, host):
    _record(op, host)
    raise ConnectionError(
        "specflow 断网守卫：网络调用被拒绝（%s -> %s）。"
        "离线模式下不应发生任何外部网络访问。" % (op, host)
    )


_orig_getaddrinfo = _socket.getaddrinfo
_orig_create_connection = _socket.create_connection


def _guarded_getaddrinfo(host, *args, **kwargs):
    if isinstance(host, str) and host not in _LOOPBACK:
        _deny("getaddrinfo", host)
    return _orig_getaddrinfo(host, *args, **kwargs)


def _guarded_create_connection(address, *args, **kwargs):
    host = address[0] if address else ""
    if isinstance(host, str) and host not in _LOOPBACK:
        _deny("create_connection", host)
    return _orig_create_connection(address, *args, **kwargs)


_socket.getaddrinfo = _guarded_getaddrinfo
_socket.create_connection = _guarded_create_connection
'''


def _apply_guard_to_self(report_path: str) -> None:
    """守卫同样作用于本进程（demo 派生前自己也不许外联）。"""
    os.environ["SPECFLOW_OFFLINE_GUARD_REPORT"] = report_path
    exec(compile(_GUARD_TEMPLATE, "specflow_offline_guard", "exec"), globals())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="specflow 全流程断网验证")
    parser.add_argument("--workdir", default=None, help="演示仓库目录（默认临时目录）")
    parser.add_argument("--platform", choices=("mock", "local"), default="mock")
    parser.add_argument("--enterprise", action="store_true")
    parser.add_argument("--keep", action="store_true", help="失败时保留现场目录")
    args = parser.parse_args(argv)

    # 现场全部放仓库内：系统 %TEMP% 在受限宿主下写入不可靠（os.open PermissionError），
    # 子进程 pytest 连败会让 TDD 回流误判为 needs_human——现场目录必须可写。
    guard_dir = ROOT / ".tmp-offline"
    report_path = guard_dir / "network-attempts.tsv"
    workdir = Path(args.workdir) if args.workdir else ROOT / ".demo" / "verify-offline"
    guard_dir.mkdir(exist_ok=True)
    (guard_dir / "sitecustomize.py").write_text(_GUARD_TEMPLATE, encoding="utf-8")

    env = os.environ.copy()
    env["SPECFLOW_OFFLINE_GUARD_REPORT"] = str(report_path)
    # TDD 回流会在演示仓库里跑 `python -m pytest`：PATH 解释器没装 pytest 时
    # 整轮必败（误判 needs_human）。检测到仓库内 .venv 就把 site-packages 注入，
    # 保证子进程与开发环境同一套依赖。
    venv_sp = ROOT / ".venv" / "Lib" / "site-packages"
    existing = env.get("PYTHONPATH", "")
    parts = [str(guard_dir)]
    if venv_sp.is_dir():
        parts.append(str(venv_sp))
    if existing:
        parts.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    env["PYTHONIOENCODING"] = "utf-8"

    _apply_guard_to_self(str(report_path))

    cmd = [
        sys.executable,
        str(ROOT / "scripts" / "demo.py"),
        "--mode",
        "mock",
        "--platform",
        args.platform,
        "--reset",
        "--workdir",
        str(workdir),
    ]
    if args.enterprise:
        cmd.append("--enterprise")

    started = time.monotonic()
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    elapsed = time.monotonic() - started

    attempts: list[dict[str, str]] = []
    if report_path.exists():
        for line in report_path.read_text(encoding="utf-8").splitlines():
            parts = line.split("\t")
            if len(parts) >= 3:
                attempts.append({"op": parts[1], "target": parts[2]})

    ok = proc.returncode == 0 and not attempts
    verdict = "PASS" if ok else "FAIL"
    print(
        f"[{verdict}] 全流程（mock LLM / {args.platform} 平台档）耗时 {elapsed:.1f}s，退出码 {proc.returncode}"
    )
    print(f"  网络尝试：{len(attempts)} 次")
    for item in attempts[:10]:
        print(f"    - {item['op']} -> {item['target']}")
    if attempts:
        print("  离线模式下不应有任何外部网络访问；完整记录见报告文件。")
    if proc.returncode != 0:
        tail = (proc.stdout or "").splitlines()[-15:]
        print("  流程失败，demo 输出末尾：")
        for line in tail:
            print(f"    | {line}")

    if ok and not args.keep:
        shutil.rmtree(guard_dir, ignore_errors=True)
    elif not ok:
        print(f"  现场（守卫/报告/演示仓库）保留在：{guard_dir}")

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
