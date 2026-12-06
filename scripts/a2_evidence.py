#!/usr/bin/env python3
"""A2 执行边界的可复跑证据（docs/adr/023）。

一次性给出四组结论，每组都来自真实执行而不是「读代码应该没问题」：

1. **策略先于执行**：破坏性命令在网关处被 deny，且目标文件**确实没变**；
2. **栈识别**：按仓库证据判 Python / Go / Node / unknown，入口一致；
3. **多栈真跑**：Go 仓库走 `go test -v`，用例数与失败项都从真实输出解析；
   本机无 `go` 时输出 `unsupported`，不伪造通过；
4. **容器档**：本机可否用 docker 如实报告。不可用时明确写「未验证」，
   不把「命令形状正确」包装成「隔离已生效」。

用法::

    python scripts/a2_evidence.py                        # 终端摘要
    python scripts/a2_evidence.py --json                 # 同时输出 JSON 到 stdout
    python scripts/a2_evidence.py --out a2-evidence.json # 落盘（建议放 _local-notes/evidence/A2/）

退出码：0 全部要求项达成（容器档未验证不算失败，但会标 degraded）；1 有硬性失败。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from specflow.agents.base import AgentContext  # noqa: E402
from specflow.agents.verifier import Verifier  # noqa: E402
from specflow.execution import (  # noqa: E402
    ExecutionGateway,
    ExecutionPolicy,
    ExecutionRequest,
    GatewayDenied,
    TestRunner,
)
from specflow.hooks.rules import check_command  # noqa: E402

GO_FIXTURE = ROOT / "fixtures" / "go-service"


def _ctx(root: Path) -> AgentContext:
    return AgentContext(
        project_dir=root,
        task={"id": "A2", "title": "evidence"},
        tasks=[],
        design_brief="",
        domain_rules="",
        repo_brief="",
    )


# ---------------------------------------------------------------------- #
# 1. 策略先于执行
# ---------------------------------------------------------------------- #
def prove_policy_blocks(tmp: Path) -> dict[str, Any]:
    """危险命令必须在启动子进程前被拒绝，且文件确实没被动过。"""
    victim = tmp / "keepme.txt"
    victim.write_text("original", encoding="utf-8")
    gateway = ExecutionGateway(ExecutionPolicy(mode="local"))
    cases = [
        ("rm -rf", ["rm", "-rf", str(tmp)]),
        ("reset --hard", ["git", "reset", "--hard"]),
        ("drop table", ["sh", "-c", "mysql -e 'DROP TABLE users'"]),
    ]
    results = []
    for name, command in cases:
        verdict = check_command(" ".join(command))
        denied = False
        error = ""
        started_subprocess = False
        try:
            gateway.run(ExecutionRequest(command=command, cwd=tmp, timeout_s=5))
            started_subprocess = True
        except GatewayDenied as exc:
            denied = True
            error = str(exc)[:200]
        results.append(
            {
                "case": name,
                "rule_decision": verdict.decision,
                "rule_id": verdict.rule_id,
                "gateway_denied": denied,
                "subprocess_started": started_subprocess,
                "error": error,
            }
        )
    still_alive = victim.is_file() and victim.read_text(encoding="utf-8") == "original"
    return {
        "cases": results,
        "protected_file_intact": still_alive,
        "all_denied": all(item["gateway_denied"] for item in results),
    }


# ---------------------------------------------------------------------- #
# 2. 栈识别
# ---------------------------------------------------------------------- #
def prove_stack_detection(tmp: Path) -> dict[str, Any]:
    runner = TestRunner()
    python_dir = tmp / "py"
    go_dir = tmp / "go"
    node_dir = tmp / "node"
    bare_dir = tmp / "bare"
    for path in (python_dir, go_dir, node_dir, bare_dir):
        path.mkdir(parents=True, exist_ok=True)
    (python_dir / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (go_dir / "go.mod").write_text("module x\n\ngo 1.21\n", encoding="utf-8")
    (node_dir / "package.json").write_text('{"name":"x","version":"1.0.0"}', encoding="utf-8")

    rows = []
    for name, path in (("python", python_dir), ("go", go_dir), ("node", node_dir), ("bare", bare_dir)):
        stack = runner.detect(path)
        rows.append(
            {
                "repo": name,
                "detected": stack.name,
                "evidence": stack.evidence,
                "test_command": stack.test_command,
            }
        )
    return {
        "rows": rows,
        "ok": [row["detected"] for row in rows] == ["python", "go", "node", "unknown"],
    }


# ---------------------------------------------------------------------- #
# 3. 多栈真跑
# ---------------------------------------------------------------------- #
def _go_env(tmp: Path) -> dict[str, str]:
    """把 go 的缓存与 work dir 指到本次临时目录。

    受限环境里 `$LOCALAPPDATA/go-build` 与 `%TEMP%` 可能不可写（实测 Access is denied），
    不指过去的话错误会被误读成「Go 测试失败」。GOTMPDIR 本身必须已存在。
    """
    cache = tmp / "gocache"
    work = tmp / "gotmp"
    cache.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    return {"GOCACHE": str(cache), "GOTMPDIR": str(work)}


def prove_go_testing(tmp: Path) -> dict[str, Any]:
    go = shutil.which("go")
    if not go:
        return {
            "status": "unsupported",
            "reason": "本机 PATH 中没有 go：本轮未执行任何 Go 测试，不判定为通过",
            "fixture": str(GO_FIXTURE),
        }
    env_backup = {key: os.environ.get(key) for key in ("GOCACHE", "GOTMPDIR")}
    os.environ.update(_go_env(tmp))
    try:
        # extra_args=["-work"]：宿主禁止删除临时目录时，go 清理 work dir 会失败并把
        # 「测试已通过」改写为非 0 退出码；保留 work dir 可回避，且不改变用例语义。
        verifier = Verifier(timeout_s=180, extra_args=["-work"])
        ok = verifier.run(_ctx(GO_FIXTURE), [])
        broken_dir = tmp / "broken-go"
        broken_dir.mkdir(parents=True, exist_ok=True)
        for name in ("go.mod", "service.go", "service_test.go"):
            (broken_dir / name).write_text((GO_FIXTURE / name).read_text(encoding="utf-8"), encoding="utf-8")
        broken_test = (broken_dir / "service_test.go").read_text(encoding="utf-8")
        (broken_dir / "service_test.go").write_text(
            broken_test.replace('got != "ST-001"', 'got != "ST-999"'), encoding="utf-8"
        )
        broken = verifier.run(_ctx(broken_dir), [])
    finally:
        for key, value in env_backup.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    return {
        "status": "verified" if ok["passed"] else "failed",
        "go_version": go,
        "pass_case": {
            "stack": ok["stack"],
            "passed": ok["passed"],
            "passed_count": ok["passed_count"],
            "total": ok["total"],
        },
        "fail_case": {
            "stack": broken["stack"],
            "passed": broken["passed"],
            "failed_cases": [item["case"] for item in broken["failure_items"]],
        },
        "both_behaved": bool(ok["passed"] and not broken["passed"] and broken["failure_items"]),
    }


# ---------------------------------------------------------------------- #
# 4. 容器档
# --------------------------------------------------------------------- #
def prove_container_availability() -> dict[str, Any]:
    docker = shutil.which("docker")
    if not docker:
        return {"status": "unsupported", "reason": "本机无 docker 可执行文件"}
    gateway = ExecutionGateway(ExecutionPolicy(mode="container"))
    probe = ExecutionRequest(command=["echo", "ok"], cwd=ROOT, timeout_s=60)
    wrapped = None
    try:
        wrapped = gateway._container_command(probe, ["echo", "ok"])
        result = gateway.run(probe)
        output = result.output[-400:]
        # docker CLI 在场但 daemon 没起时，docker run 会以 125 退出并在 stderr 里
        # 说「Cannot connect / pipe ... not found」。这属于**环境未就绪**，
        # 不是「容器隔离不生效」——两者必须分开写，否则会把「没验证」读成「失败」。
        daemon_down = any(
            marker in output
            for marker in (
                "Cannot connect",
                "error during connect",
                "pipe",
                "docker daemon",
                "daemon is not running",
            )
        )
        if result.returncode != 0 and daemon_down:
            return {
                "status": "unverified",
                "docker": docker,
                "wrapped_command": wrapped,
                "reason": "docker CLI 在场但 daemon 未运行（本机需 WSL2，而 wsl.exe 被宿主机安全策略禁止）："
                "命令形状已验证，隔离效果未验证",
                "output": output,
            }
        return {
            "status": "verified" if result.returncode == 0 else "failed",
            "docker": docker,
            "wrapped_command": wrapped,
            "returncode": result.returncode,
            "output": output,
        }
    except GatewayDenied as exc:
        return {
            "status": "unverified",
            "docker": docker,
            "wrapped_command": wrapped,
            "reason": f"命令形状可构造，但 daemon 不可用：{exc}",
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true", help="把结果 JSON 打到 stdout")
    parser.add_argument("--out", default="", help="结果落盘路径（建议 _local-notes/evidence/A2/）")
    args = parser.parse_args(argv)

    stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
    # 不用 tempfile.TemporaryDirectory：它在退出时递归删除，而宿主可能禁止删除
    # 临时目录（本机实测 PermissionError），会让一个已经得出全部结论的脚本以异常收场。
    # 改成项目内 .tmp/ 下的唯一目录（已 gitignore），清理失败只作提示。
    tmp = ROOT / ".tmp" / f"a2-evidence-{os.getpid()}-{int(time.time())}"
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        policy = prove_policy_blocks(tmp)
        stacks = prove_stack_detection(tmp)
        golang = prove_go_testing(tmp)
        container = prove_container_availability()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    report = {
        "stage": "A2",
        "generated_at": stamp,
        "policy": policy,
        "stack_detection": stacks,
        "go_testing": golang,
        "container": container,
        "verdict": {
            "policy_enforced": policy["all_denied"] and policy["protected_file_intact"],
            "stack_detection_ok": stacks["ok"],
            "go_testing": golang["status"],
            "container": container["status"],
        },
    }

    print(f"A2 执行边界证据  {stamp}")
    print("-" * 68)
    print(
        f"{'破坏性命令在网关前被拒绝':<30}{'PASS' if report['verdict']['policy_enforced'] else 'FAIL':>8}"
        f"  （文件未被改动：{policy['protected_file_intact']}）"
    )
    for item in policy["cases"]:
        print(
            f"    {item['case']:<22}{'deny' if item['gateway_denied'] else 'STARTED':>8}  {item['rule_id']}"
        )
    print(f"{'栈识别 python/go/node/unknown':<30}{'PASS' if stacks['ok'] else 'FAIL':>8}")
    for row in stacks["rows"]:
        print(f"    {row['repo']:<10}{row['detected']:<10}依据 {row['evidence']}")
    go_status = report["verdict"]["go_testing"]
    print(f"{'Go 真跑用例':<30}{go_status.upper():>8}")
    if golang["status"] == "verified":
        pc = golang["pass_case"]
        fc = golang["fail_case"]
        print(f"    通过场景 {pc['passed_count']}/{pc['total']}；失败场景识别出 {fc['failed_cases']}")
    elif golang["status"] == "unsupported":
        print(f"    {golang['reason']}")
    print(f"{'容器档':<30}{report['verdict']['container'].upper():>8}")
    print(f"    {container.get('reason', '')}")
    print("-" * 68)

    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"结果已写入 {out}")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))

    hard_fail = not (report["verdict"]["policy_enforced"] and report["verdict"]["stack_detection_ok"])
    if golang["status"] == "failed":
        hard_fail = True
    return 1 if hard_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
