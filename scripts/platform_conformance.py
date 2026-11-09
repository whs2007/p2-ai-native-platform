#!/usr/bin/env python3
"""平台契约黑盒符合性运行器（docs/18、ADR-021）。

对**任意**实现了 12 个端点的服务做黑盒验证，不复用 `HttpPlatform`，
因而可以验证第三方网关、`PLATFORM_MODE=oss` 适配器或内置 stub。

用法::

    python scripts/platform_conformance.py --self-test
    python scripts/platform_conformance.py --base-url http://127.0.0.1:8765 --token dev-token
    python scripts/platform_conformance.py --base-url https://gateway.example.com --token "$TOKEN" --json
    python scripts/platform_conformance.py --base-url ... --quick          # 只读启动预检
    python scripts/platform_conformance.py --base-url ... --allow-skip     # 允许实现方声明不支持的能力

退出码：0 全部通过；2 契约不符（或严格模式下有 SKIP）；1 参数/连接错误。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from specflow.platforms.conformance import run_conformance
from specflow.platforms.stub_server import make_server


def _self_test(token: str, timeout_s: float, *, quick: bool, rpc_method: str):
    """起一个只监听 127.0.0.1 随机端口的内置 stub，跑完立刻关闭。"""
    server = make_server(port=0, token=token)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        return run_conformance(
            f"http://127.0.0.1:{port}",
            token,
            quick=quick,
            rpc_method=rpc_method,
            timeout_s=timeout_s,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="平台契约黑盒符合性检查")
    parser.add_argument("--base-url", default="", help="被测服务根地址，例如 http://127.0.0.1:8765")
    parser.add_argument("--self-test", action="store_true", help="对内置 stub 自检，无需外部服务")
    parser.add_argument("--token", default="dev-token", help="Bearer 令牌")
    parser.add_argument("--timeout", type=float, default=5.0, help="单次请求超时（秒）")
    parser.add_argument("--quick", action="store_true", help="只做只读启动预检，不产生写动作")
    parser.add_argument(
        "--allow-skip", action="store_true", help="允许实现方声明不支持的能力（SKIP 不算失败）"
    )
    parser.add_argument("--doc-id", default="", help="指定用于检查的文档 ID（默认取列表第一项）")
    parser.add_argument("--feature-name", default="specflow-conformance", help="用于幂等创建的 feature 名称")
    parser.add_argument("--rpc-method", default="visit.import.validate", help="实现方提供的 RPC 方法名")
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告（含每项状态）")
    args = parser.parse_args(argv)

    if not args.self_test and not args.base_url:
        parser.error("需要 --base-url 或 --self-test")
    if args.timeout <= 0:
        parser.error("--timeout 必须大于 0")

    try:
        if args.self_test:
            report = _self_test(
                args.token,
                args.timeout,
                quick=args.quick,
                rpc_method=args.rpc_method,
            )
        else:
            report = run_conformance(
                args.base_url,
                args.token,
                quick=args.quick,
                doc_id=args.doc_id or None,
                feature_name=args.feature_name,
                rpc_method=args.rpc_method,
                timeout_s=args.timeout,
            )
    except Exception as exc:
        print(f"[ERROR] 检查无法执行：{exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report.as_dict(allow_skip=args.allow_skip), ensure_ascii=False, indent=2))
    else:
        print(report.render())
        if report.skipped:
            print(
                f"提示：{report.skipped} 项能力被实现方声明为不支持；严格模式下不算通过（--allow-skip 可放行）"
            )
    return 0 if report.is_ok(allow_skip=args.allow_skip) else 2


if __name__ == "__main__":
    raise SystemExit(main())
