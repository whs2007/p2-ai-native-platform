"""specflow CLI：init / run / status / gate / hook / doctor / restore / unlock。

设计：子命令只做参数解析与展示，业务逻辑下沉到 engine/artifacts/hooks；
所有重模块在 handler 内**延迟 import**，保证 `python -m specflow hook ...` 在
其他模块尚未就绪时也能工作（并行开发期）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from specflow import __version__
from specflow.config import Settings
from specflow.errors import NeedsHuman, SpecflowError, UsageError
from specflow.util import dump_json, load_json, parse_kv_flags, read_text

HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse")

_AUDIT_STATUS_LABEL = {
    "intact": "完整",
    "empty": "空链（尚未写入事件）",
    "missing": "缺失（疑似被整体清除或回滚）",
    "broken": "已损坏",
}

_MINIMAL_AGENTS = """# AGENTS.md — {repo} 基线规则

> 版本：v0.1 ｜ 更新：{stamp} ｜ 由 specflow 维护，人工可编辑
> 提示：执行 `specflow run "/project-init"` 生成完整仓库画像与命令基线。

## 1. 仓库画像
- 待 `/project-init` 生成

## 2. 工程规则（每条都必须可判定）
- R-01 文件读写使用 `pathlib` 与 `encoding="utf-8"`
- R-02 不引入新依赖，除非在 `design.md` 选型表中列出理由

## 3. 流程规则
- 进入 `/plan-task` 前 `design.md` 必须 approved
- 阶段产物写入 `.spec/artifacts/`，不得写到仓库根

## 4. 命令基线
| 用途 | 命令 |
|---|---|
| 测试 | `pytest -q` |

## 5. 变更记录
- v0.1 ← 初始化（`specflow init`）
"""


# ---------------------------------------------------------------------- #
# 参数解析
# ---------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    from specflow.migrations import CURRENT_SCHEMA

    parser = argparse.ArgumentParser(
        prog="specflow",
        description="Spec 驱动的 Agentic 研发流水线（9 阶段命令 + 4 Hooks + 多角色 TDD）",
    )
    parser.add_argument("--version", action="version", version=f"specflow {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="在目标仓库安装 .spec 骨架、hooks.json、AGENTS.md 初版")
    p_init.add_argument("--target", default=None, help="目标仓库路径（默认当前目录）")
    p_init.add_argument("--force", action="store_true", help="覆盖已有 AGENTS.md/hooks.json")
    p_init.set_defaults(func=cmd_init)

    p_run = sub.add_parser(
        "run", aliases=["stage"], help='执行阶段命令，如 run "/prd-input docs/prd/visit-import.md"'
    )
    p_run.add_argument(
        "words", nargs=argparse.REMAINDER, help="阶段命令与参数（--task/--all/--file 等原样透传）"
    )
    p_run.set_defaults(func=cmd_run)

    p_status = sub.add_parser("status", help="展示 9 阶段（2 初始化 + 7 主链路）/ 门控 / 产物状态")
    p_status.add_argument("--check", action="store_true", help="做产物字段与 hash 校验")
    p_status.add_argument("--json", action="store_true", help="输出 JSON")
    p_status.set_defaults(func=cmd_status)

    p_gate = sub.add_parser("gate", help="人工门控：approve/reject/supersede/revise")
    p_gate.add_argument("action", choices=("approve", "reject", "supersede", "revise"))
    p_gate.add_argument("name", help="门控名或产物名：design / agents-md / design.md")
    p_gate.add_argument("--as", dest="as_user", default=None, help="操作人（写入 state.json）")
    p_gate.add_argument("--note", default=None, help="门控说明/打回意见")
    p_gate.set_defaults(func=cmd_gate)

    p_hook = sub.add_parser("hook", help="Hook 协议入口（读 stdin JSON，写 stdout JSON）")
    p_hook.add_argument("event", choices=HOOK_EVENTS)
    p_hook.set_defaults(func=cmd_hook)

    p_doctor = sub.add_parser("doctor", help="环境与配置自检")
    p_doctor.add_argument("--json", action="store_true", help="输出 JSON")
    p_doctor.set_defaults(func=cmd_doctor)

    p_restore = sub.add_parser("restore", help="从 .spec/backup 回滚产物")
    p_restore.add_argument("name", help="产物名，如 design.md")
    p_restore.add_argument("--version", type=int, default=None, help="版本号，默认倒数第一个备份")
    p_restore.set_defaults(func=cmd_restore)

    p_rewind = sub.add_parser("rewind", help="阶段级回退：把流水线退回到指定阶段并重做下游")
    p_rewind.add_argument("stage", help="目标阶段：S3 / /tech-design / tech-design")
    p_rewind.add_argument("--as", dest="as_user", default=None, help="操作人（写入 state.json）")
    p_rewind.add_argument("--reason", default=None, help="回退原因（写审计与门控说明）")
    p_rewind.add_argument("--dry-run", action="store_true", help="只展示计划，不落盘")
    p_rewind.add_argument("--json", action="store_true", help="输出 JSON")
    p_rewind.set_defaults(func=cmd_rewind)

    p_unlock = sub.add_parser("unlock", help="清理残留写锁")
    p_unlock.add_argument("name", help="产物名，如 design.md")
    p_unlock.add_argument("--force", action="store_true", help="确认清理")
    p_unlock.set_defaults(func=cmd_unlock)

    p_web = sub.add_parser("web", help="启动本地 Web 控制台（阶段/门控/产物/Trace/运行）")
    p_web.add_argument("--host", default="127.0.0.1", help="监听地址（默认仅本机）")
    p_web.add_argument("--port", type=int, default=8030, help="端口（默认 8030）")
    p_web.add_argument("--project", default=None, help="目标仓库路径（默认当前目录）")
    p_web.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    p_web.add_argument(
        "--allow-remote",
        action="store_true",
        help="允许绑定非 127.0.0.1 地址（控制台已强制访问令牌，仍不建议公网暴露）",
    )
    p_web.add_argument(
        "--token",
        default=None,
        help="固定访问令牌（默认随机生成）。仅限本机/内网监控抓取等场景：Prometheus 需带同一令牌才能读 /metrics",
    )
    p_web.set_defaults(func=cmd_web)

    p_auth = sub.add_parser("auth", help="本地身份令牌（SSO 统一身份的等价实现）")
    auth_sub = p_auth.add_subparsers(dest="auth_action", required=True)
    p_issue = auth_sub.add_parser("issue", help="签发 HMAC-SHA256 身份令牌")
    p_issue.add_argument("--as", dest="as_user", default=None, help="操作人名（默认取 SPECFLOW_OWNER）")
    p_issue.add_argument(
        "--role", action="append", default=None, help="角色，可重复（默认 developer/gate-approver）"
    )
    p_issue.add_argument("--ttl", type=int, default=86400, help="有效期秒数（默认 86400）")
    p_issue.add_argument(
        "--show-token", action="store_true", help="在终端明文回显令牌（默认只写文件，避免进入 shell history）"
    )
    p_issue.set_defaults(func=cmd_auth_issue)
    p_oidc = auth_sub.add_parser(
        "oidc-login",
        help="OIDC 设备流登录（RFC 8628）：公开 IdP 拿真身份后映射为本地令牌",
    )
    p_oidc.add_argument(
        "--issuer",
        default=os.environ.get("SPECFLOW_OIDC_ISSUER", ""),
        help="IdP issuer（预设 'github' 或 https://...）",
    )
    p_oidc.add_argument(
        "--client-id", default=os.environ.get("SPECFLOW_OIDC_CLIENT_ID", ""), help="OAuth client_id"
    )
    p_oidc.add_argument(
        "--scope", default="openid profile email", help="授权范围（默认 openid profile email）"
    )
    p_oidc.add_argument("--ttl", type=int, default=86400, help="本地令牌有效期秒数（默认 86400）")
    p_oidc.set_defaults(func=cmd_auth_oidc_login)

    p_org = sub.add_parser("org", help="组织级工程知识库（跨项目规则复用）")
    p_org.add_argument("--json", action="store_true", help="输出 JSON")
    p_org.set_defaults(func=cmd_org_show)

    p_audit = sub.add_parser("audit", help="防篡改审计链：校验完整性 / 增量校验 / 归档 / 查看事件")
    p_audit.add_argument("--verify", action="store_true", help="校验链完整性（默认执行）")
    p_audit.add_argument(
        "--from-seq",
        dest="from_seq",
        type=int,
        default=None,
        help="从第 N 条开始增量校验（跳过此前区间的哈希计算）",
    )
    p_audit.add_argument("--rotate", action="store_true", help="归档最老分片（配合 --keep）")
    p_audit.add_argument("--keep", type=int, default=5, help="--rotate 时保留的分片数（默认 5）")
    p_audit.add_argument("--tail", type=int, default=8, help="展示最近 N 条事件")
    p_audit.add_argument("--json", action="store_true", help="输出 JSON")
    p_audit.set_defaults(func=cmd_audit_show)

    p_ent = sub.add_parser("enterprise", help="企业级配置档：RBAC / 熔断 / 幂等 / 作业 / 审计")
    p_ent.add_argument("--json", action="store_true", help="输出 JSON")
    p_ent.set_defaults(func=cmd_enterprise_show)

    p_clarify = sub.add_parser("clarify", help="需求澄清门禁：规则式检出 PRD 模糊点并产出问题清单（E2）")
    p_clarify.add_argument("--strict", action="store_true", help="检出模糊点即返回退出码 2（供 CI 阻断）")
    p_clarify.add_argument("--require-answered", action="store_true", help="存在未答复问题时返回退出码 2")
    p_clarify.add_argument("--check", action="store_true", help="只读检查：不落盘、不升版本")
    p_clarify.add_argument("--answers-file", type=Path, default=None, help="JSON 文件：{问题ID: 回答}")
    p_clarify.add_argument("--json", action="store_true")
    p_clarify.add_argument("--source", default="prd.md", help="来源标注（默认 prd.md）")
    p_clarify.set_defaults(func=cmd_clarify)

    p_prov = sub.add_parser("provenance", help="代码级溯源：产物↔模型调用的机器可验证关联（E1）")
    p_prov.add_argument("--json", action="store_true")
    p_prov.set_defaults(func=cmd_provenance, provenance_action="list")
    prov_sub = p_prov.add_subparsers(dest="provenance_action")
    # 子命令的 --json 用 SUPPRESS：否则子解析器默认值会覆盖父命令已解析的 --json
    p_prov_list = prov_sub.add_parser("list", help="列出所有溯源记录")
    p_prov_list.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_prov_list.set_defaults(func=cmd_provenance)
    p_prov_show = prov_sub.add_parser("show", help="展示一条溯源记录的调用明细")
    p_prov_show.add_argument("artifact", help="产物名，如 design.md")
    p_prov_show.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_prov_show.set_defaults(func=cmd_provenance)
    p_prov_verify = prov_sub.add_parser("verify", help="校验签名/产物 hash/历史链（失败返回退出码 2）")
    p_prov_verify.add_argument("artifact", help="产物名")
    p_prov_verify.add_argument("--version", type=int, default=None, help="期望产物版本（可选）")
    p_prov_verify.add_argument("--strict", action="store_true", help="warning 也算失败（CI 用）")
    p_prov_verify.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_prov_verify.set_defaults(func=cmd_provenance)
    p_prov_audit = prov_sub.add_parser("audit", help="批量核对全部溯源记录（CI/合规）")
    p_prov_audit.add_argument("--strict", action="store_true", help="warning 也算失败")
    p_prov_audit.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_prov_audit.set_defaults(func=cmd_provenance)
    p_prov_rotate = prov_sub.add_parser("rotate-key", help="轮换本地签名密钥（旧钥归档，历史仍可验）")
    p_prov_rotate.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_prov_rotate.set_defaults(func=cmd_provenance)

    p_migrate = sub.add_parser(
        "migrate",
        help="数据 schema 迁移：检查/预演/执行 .spec 状态升级（M1，可回滚）",
    )
    p_migrate.add_argument("--check", action="store_true", help="只读检查：有未完成迁移返回退出码 2（CI 用）")
    p_migrate.add_argument("--dry-run", action="store_true", help="预演：只报告会改什么，不落盘")
    p_migrate.add_argument("--to", type=int, default=None, help=f"目标版本（默认 {CURRENT_SCHEMA}）")
    p_migrate.add_argument("--json", action="store_true")
    p_migrate.set_defaults(func=cmd_migrate)

    p_metrics = sub.add_parser("metrics", help="可观测性出口：Prometheus 文本或 JSON 指标快照")
    p_metrics.add_argument("--format", choices=("prometheus", "json"), default="prometheus")
    p_metrics.set_defaults(func=cmd_metrics)

    p_slo = sub.add_parser("slo", help="SLO 与错误预算：按窗口从阶段事件流计算达成率")
    p_slo.add_argument("--days", type=int, default=7, help="统计窗口天数（默认 7）")
    p_slo.add_argument("--json", action="store_true", help="输出 JSON")
    p_slo.add_argument(
        "--fail-on-miss",
        action="store_true",
        help="存在未达标 SLO 时以退出码 2 结束（供 CI 使用；默认只观测不阻断）",
    )
    p_slo.set_defaults(func=cmd_slo)

    p_cost = sub.add_parser("cost", help="成本计量与预算硬闸：status / report / pricing（批次 B）")
    p_cost.add_argument("--json", action="store_true")
    p_cost.add_argument(
        "--fail-on-budget",
        action="store_true",
        help="已达预算上限时以退出码 2 结束（供 CI 巡检；默认只观测）",
    )
    p_cost.set_defaults(func=cmd_cost, cost_action="status")
    cost_sub = p_cost.add_subparsers(dest="cost_action")
    # 子命令参数一律 SUPPRESS 默认值：否则子解析器的默认会覆盖父命令已解析的值
    p_cost_status = cost_sub.add_parser("status", help="今日/本月花费、预算余量与未定价调用")
    p_cost_status.add_argument("--days", type=int, default=32, help="账本读取窗口（默认 32 天）")
    p_cost_status.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_cost_status.add_argument("--fail-on-budget", action="store_true", default=argparse.SUPPRESS)
    p_cost_status.set_defaults(func=cmd_cost, cost_action="status")
    p_cost_report = cost_sub.add_parser("report", help="按租户/项目/阶段/模型聚合花费")
    p_cost_report.add_argument("--by", default="tenant", help="聚合维度：tenant/project/stage/model/mode/day")
    p_cost_report.add_argument("--days", type=int, default=7, help="统计窗口天数（默认 7）")
    p_cost_report.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_cost_report.set_defaults(func=cmd_cost, cost_action="report")
    p_cost_pricing = cost_sub.add_parser("pricing", help="查看价格表，或写出价格表模板")
    p_cost_pricing.add_argument("--write-example", action="store_true", help="写出 .spec/pricing.json 模板")
    p_cost_pricing.add_argument("--force", action="store_true", help="允许覆盖已存在的价格表")
    p_cost_pricing.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_cost_pricing.set_defaults(func=cmd_cost, cost_action="pricing")

    p_ret = sub.add_parser("retention", help="数据生命周期：保留期盘点 / 软删除 / 回收站（批次 C）")
    p_ret.add_argument("--json", action="store_true")
    p_ret.set_defaults(func=cmd_retention, retention_action="audit")
    ret_sub = p_ret.add_subparsers(dest="retention_action")
    p_ret_audit = ret_sub.add_parser("audit", help="盘点超保留期的产物（只读）")
    p_ret_audit.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_ret_audit.add_argument(
        "--fail-on-expired",
        action="store_true",
        default=argparse.SUPPRESS,
        help="存在过期产物时以退出码 2 结束（供 CI 巡检）",
    )
    p_ret_audit.set_defaults(func=cmd_retention, retention_action="audit")
    p_ret_purge = ret_sub.add_parser("purge", help="把过期（或指定）产物移入回收站；默认只演练")
    p_ret_purge.add_argument("--name", action="append", default=None, help="指定产物名（可重复）")
    p_ret_purge.add_argument("--confirm", action="store_true", help="真正执行（不加则只演练）")
    p_ret_purge.add_argument("--reason", default="", help="删除原因（写入回收站 manifest 与溯源标记）")
    p_ret_purge.add_argument("--as", dest="as_user", default=None, help="操作人")
    p_ret_purge.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_ret_purge.set_defaults(func=cmd_retention, retention_action="purge")
    p_ret_trash = ret_sub.add_parser("trash", help="查看回收站；--empty 清空到期批次")
    p_ret_trash.add_argument("--empty", action="store_true", help="清空超过 --older-than 天的批次")
    p_ret_trash.add_argument(
        "--older-than", dest="older_than", type=int, default=30, help="批次保留天数（默认 30）"
    )
    p_ret_trash.add_argument("--confirm", action="store_true", help="真正执行删除")
    p_ret_trash.add_argument("--shred", action="store_true", help="删除前用 0 覆写（防取证恢复）")
    p_ret_trash.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_ret_trash.set_defaults(func=cmd_retention, retention_action="trash")

    p_backup = sub.add_parser("backup", help="整仓快照：.spec → zip（sha256 + 轮转，供 cron/CI 调度）")
    p_backup.add_argument("--out", default=None, help="快照输出目录（默认 .spec/backup/snapshots）")
    p_backup.add_argument("--keep", type=int, default=5, help="保留最近 N 份（0 = 不轮转，默认 5）")
    p_backup.add_argument("--include-traces", action="store_true", help="一并打包 .spec/traces（默认跳过）")
    p_backup.add_argument("--list", action="store_true", help="只列出已有快照，不新建")
    p_backup.add_argument("--json", action="store_true")
    p_backup.set_defaults(func=cmd_backup)

    p_revoke = auth_sub.add_parser("revoke", help="按 jti 撤销身份令牌（撤销后审批一律拒绝）")
    p_revoke.add_argument("--jti", required=True, help="令牌 jti")
    p_revoke.add_argument("--reason", default="", help="撤销原因")
    p_revoke.add_argument("--as", dest="as_user", default=None, help="操作人")
    p_revoke.set_defaults(func=cmd_auth_revoke)

    p_rotate = auth_sub.add_parser("rotate", help="轮换签名密钥（旧密钥保留用于验签）")
    p_rotate.add_argument("--as", dest="as_user", default=None, help="操作人")
    p_rotate.set_defaults(func=cmd_auth_rotate)
    return parser


def cmd_auth_issue(args: argparse.Namespace, settings: Settings) -> int:
    """签发并落盘本地身份令牌；显式 `--as` / `--role` 便于演示不同审批人。"""
    from specflow import auth
    from specflow.enterprise.runtime import maybe_runtime
    from specflow.util import atomic_write_text

    runtime = maybe_runtime(settings)
    secret_file = settings.spec_dir / "platform" / "identity.key"
    if runtime is not None:
        runtime.bootstrap_secret()
        kid, secret = runtime.registry.active()
    else:
        kid = None
        secret = (
            str(settings.org_secret).encode("utf-8")
            if settings.org_secret
            else auth.load_or_create_secret(secret_file)
        )
    claims = auth.default_claims(settings)
    if args.as_user:
        name = str(args.as_user).strip()
        claims["name"] = name
        claims["display_name"] = name
        claims["user_id"] = name.replace(" ", ".").lower()
        claims["email"] = f"{claims['user_id']}@local.specflow"
    if args.role:
        claims["roles"] = [str(item) for item in args.role]
    if runtime is not None:
        claims["jti"] = runtime.registry.new_jti()
        claims["kid"] = str(kid)
    token = auth.issue_token(claims, secret, ttl_s=max(1, int(args.ttl)), kid=kid)
    path = auth.identity_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps({"token": token, **claims}, ensure_ascii=False, indent=2))
    try:  # 身份令牌文件仅本人可读
        os.chmod(path, 0o600)
    except OSError:
        pass
    print(f"[specflow] 已签发身份令牌（有效期 {args.ttl}s）")
    print(f"  操作人：{claims['name']} ｜ 角色：{', '.join(claims['roles'])}")
    print(f"  令牌文件：{path}")
    if getattr(args, "show_token", False):
        print(f"  PLATFORM_TOKEN={token}")
    else:
        print("  令牌已落盘，默认不回显（避免进入 shell history）；需要明文请加 --show-token")
    if runtime is not None:
        runtime.audit.emit(
            action="identity.issue",
            actor=claims["name"],
            roles=claims["roles"],
            detail={"jti": claims.get("jti", ""), "kid": str(kid or ""), "ttl": args.ttl},
        )
        print(f"  jti：{claims.get('jti', '—')} ｜ kid：{kid}")
    return 0


def cmd_auth_oidc_login(args: argparse.Namespace, settings: Settings) -> int:
    """OIDC 设备流登录：公开 IdP 拿可验身份 → 映射 claims → 签发本地令牌。

    角色**只发默认 [developer]**（fail-closed，与 A2-3 一致）：OIDC 不自动带审批权，
    需要 gate-approver 时用 `auth issue --role` 显式本地授予。
    """
    from specflow import auth
    from specflow.enterprise.runtime import maybe_runtime
    from specflow.oidc import device_login
    from specflow.util import atomic_write_text

    result = device_login(issuer=args.issuer, client_id=args.client_id, scope=args.scope)
    if result.status == "unsupported":
        print(f"[specflow] OIDC 设备流不可用：{result.detail}")
        return 3
    if result.status == "failed":
        print(f"[specflow] OIDC 登录失败（{result.provider or '未知 IdP'}）：{result.detail}")
        return 4
    claims = result.claims
    runtime = maybe_runtime(settings)
    secret_file = settings.spec_dir / "platform" / "identity.key"
    if runtime is not None:
        runtime.bootstrap_secret()
        kid, secret = runtime.registry.active()
        claims["jti"] = runtime.registry.new_jti()
        claims["kid"] = str(kid)
    else:
        kid = None
        secret = (
            str(settings.org_secret).encode("utf-8")
            if settings.org_secret
            else auth.load_or_create_secret(secret_file)
        )
    token = auth.issue_token(claims, secret, ttl_s=max(1, int(args.ttl)), kid=kid)
    path = auth.identity_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps({"token": token, **claims}, ensure_ascii=False, indent=2))
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    print(f"[specflow] OIDC 登录成功（{result.provider}）：{claims['name']} <{claims['email']}>")
    print(f"  身份：{claims['user_id']} ｜ 角色：{', '.join(claims['roles'])}（审批权须本地显式授予）")
    print(f"  令牌文件：{path}（有效期 {args.ttl}s）")
    if runtime is not None:
        runtime.audit.emit(
            action="identity.oidc_login",
            actor=claims["name"],
            roles=claims["roles"],
            detail={"idp": result.provider, "user_id": claims["user_id"], "jti": claims.get("jti", "")},
        )
    return 0


def cmd_org_show(args: argparse.Namespace, settings: Settings) -> int:
    """查看组织知识库：已验证规则、来源项目、待审冲突。"""
    from specflow.org_knowledge import OrgStore

    org = OrgStore.from_settings(settings)
    data = {
        "enabled": org.enabled,
        "root": str(org.root),
        **org.summary(),
        "rules": org.rules(limit=20),
        "pending_conflicts": org.conflicts(),
    }
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    state = "启用" if org.enabled else "未启用（SPECFLOW_ORG_ENABLED=1 或 PLATFORM_MODE=local 开启）"
    print(f"[specflow] 组织知识库：{state} ｜ 路径：{org.root}")
    print(
        f"  已验证规则：{data.get('rule_count', 0)} 条 ｜ 来源项目：{', '.join(data.get('projects') or []) or '—'}"
    )
    print(f"  待审冲突：{len(data['pending_conflicts'])} 条")
    for rule in data["rules"]:
        print(f"  - {rule.get('id')} {rule.get('text')}（来自 {rule.get('source_project')}）")
    return 0


def cmd_audit_show(args: argparse.Namespace, settings: Settings) -> int:
    """校验 hash-chain 并展示最近事件；链损坏时返回退出码 2。"""
    from specflow.enterprise.audit import AuditLog

    log = AuditLog.from_settings(settings)
    if not log.enabled:
        print("[specflow] 审计链未启用（SPECFLOW_ENTERPRISE=1 或 SPECFLOW_AUDIT=1 开启）")
        return 0
    rotation = None
    if getattr(args, "rotate", False):
        rotation = log.rotate(getattr(args, "keep", 5))
    report = log.verify(from_seq=getattr(args, "from_seq", None))
    data = {"enabled": True, **report, "rotation": rotation, "recent": log.tail(args.tail)}
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
        return 0 if report["ok"] else 2
    label = _AUDIT_STATUS_LABEL.get(report["status"], report["status"])
    print(
        f"[specflow] 审计链：{label} ｜ {report['count']} 条（本次校验 {report['verified']} 条） ｜ {log.chain_path}"
    )
    print(f"  外部锚点：seq={report['anchor']['seq']} ｜ {log.anchor_path}")
    if rotation:
        print(
            f"  归档：删除 {rotation['removed']} 个分片，保留 {rotation['kept']} 个，base_seq={rotation['base_seq']}"
        )
    if not report["ok"]:
        print(f"  断点：#{report['broken_at']} {report['reason']}")
    for event in data["recent"]:
        print(
            f"  #{event.get('seq')} {event.get('action')} [{event.get('outcome')}] "
            f"{event.get('actor')} → {event.get('resource') or '—'}"
        )
    return 0 if report["ok"] else 2


def cmd_enterprise_show(args: argparse.Namespace, settings: Settings) -> int:
    """企业级配置档快照：权限、密钥、熔断、幂等、作业、审计链。"""
    from specflow.enterprise.runtime import maybe_runtime

    runtime = maybe_runtime(settings)
    data: dict[str, Any] = (
        runtime.snapshot()
        if runtime is not None
        else {
            "enabled": False,
            "hint": "SPECFLOW_ENTERPRISE=1 开启（单独开审计用 SPECFLOW_AUDIT=1）",
        }
    )
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
        return 0
    if not data.get("enabled"):
        print(f"[specflow] 企业级配置档未启用：{data['hint']}")
        return 0
    print(
        f"[specflow] 企业级配置档：RBAC={'强制' if data['rbac_enforced'] else '仅审计'} "
        f"｜ 默认角色 {data['default_role'] or 'developer,gate-approver'}"
    )
    audit = data["audit"]
    print(f"  审计链：{'完整' if audit['ok'] else '损坏'}，{audit['count']} 条事件")
    tokens = data["tokens"]
    print(
        f"  密钥：{tokens['key_count']} 把（active={tokens['active_kid']}）｜ 撤销 jti：{tokens['revoked_count']}"
    )
    print(f"  作业：{data['jobs']['total']} 个 {data['jobs']['by_state'] or '{}'}")
    print(
        f"  熔断：{data['circuits'] or '无失败记录'} ｜ 幂等缓存 {data['idempotency'].get('entries', 0)} 条"
    )
    calls = data.get("resilient") or {}
    if calls:
        print(
            f"  平台调用 {calls.get('call_count', 0)} 次 ｜ 重试 {calls.get('retry_count', 0)} 次 ｜ 幂等命中 {calls.get('idempotent_hits', 0)} 次"
        )
    return 0


def cmd_clarify(args: argparse.Namespace, settings: Settings) -> int:
    """需求澄清门禁：规则式检测 PRD 模糊点，产出问题清单（E2）。"""
    from specflow.clarify import analyze, load_existing_answers, load_prd_text, save_report

    text = load_prd_text(settings)
    if not text.strip():
        print("[specflow] 未找到 PRD 输入（先跑 /prd-input，或放 docs/prd/prd.md）", file=sys.stderr)
        return 3  # ADR-010：需人工补充输入

    answers: dict[str, str] = {}
    answers_file = getattr(args, "answers_file", None)
    if answers_file is not None:
        try:
            raw = json.loads(Path(answers_file).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise UsageError(f"答案文件无法解析：{answers_file}（{exc}）") from exc
        if not isinstance(raw, dict):
            raise UsageError('答案文件必须是 JSON 对象：{"Q-01": "回答"}')
        answers = {str(k): str(v) for k, v in raw.items() if str(v).strip()}

    report = analyze(text, source=getattr(args, "source", "prd.md"))
    known = {**load_existing_answers(settings), **answers}
    pending = [question for question in report.questions if not known.get(question.id, "").strip()]

    path: Path | None = None
    if not getattr(args, "check", False):
        path = save_report(settings, report, answers=answers)

    if args.json:
        payload = report.to_dict()
        payload["unresolved"] = [question.id for question in pending]
        payload["checked_only"] = bool(getattr(args, "check", False))
        payload["artifact"] = str(path) if path else None
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        mode = "只读检查" if getattr(args, "check", False) else "澄清检测"
        print(
            f"[specflow] {mode}：{len(report.questions)} 个模糊点，{len(pending)} 个未答复"
            + (f" → {path}" if path else "")
        )
        for question in report.questions:
            mark = "✓" if known.get(question.id, "").strip() else "?"
            print(f"  {mark} {question.id} [{question.signal}] {question.question}")

    if getattr(args, "require_answered", False) and pending:
        return 2
    if getattr(args, "strict", False) and report.questions:
        return 2
    return 0


def cmd_provenance(args: argparse.Namespace, settings: Settings) -> int:
    """代码级溯源：列出/展示/校验/批量审计产物↔模型调用的绑定记录（E1）。"""
    from specflow.artifacts.store import ArtifactStore
    from specflow.provenance import (
        audit,
        list_artifacts,
        load_history,
        load_status,
        rotate_key,
        verify,
    )

    action = getattr(args, "provenance_action", "list")

    if action == "list":
        names = list_artifacts(settings)
        corrupt = [name for name in names if load_status(settings, name)[0] == "corrupt"]
        if args.json:
            print(
                json.dumps(
                    {"artifacts": names, "count": len(names), "corrupt": corrupt},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"[specflow] 溯源记录 {len(names)} 条：{', '.join(names) if names else '（无）'}")
            if corrupt:
                print(f"  ⚠ 记录损坏：{', '.join(corrupt)}（用 audit 查看详情）", file=sys.stderr)
        return 0

    if action == "rotate-key":
        old_kid, new_kid = rotate_key(settings)
        payload = {
            "old_key_id": old_kid,
            "new_key_id": new_kid,
            "archived": f".spec/platform/provenance-keys/{old_kid}.key",
            "note": "旧钥已归档继续验签；跨机验签需把归档钥分发到对方同名目录",
        }
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"[specflow] 密钥已轮换：{old_kid} → {new_kid}")
            print(f"  旧钥归档：{payload['archived']}（历史记录仍可验签）")
        return 0

    if action == "audit":
        report = audit(settings)
        warned = report["warned"]
        failed = report["failed"]
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(
                f"[specflow] 溯源审计：{report['passed']}/{report['total']} 通过，"
                f"{failed} 失败，{warned} 有告警"
            )
            for item in report["results"]:
                if not item["ok"]:
                    print(f"  ✗ {item['artifact']}")
                    for reason in item["reasons"]:
                        print(f"      - {reason}")
                elif item["warnings"] and getattr(args, "strict", False):
                    print(f"  ! {item['artifact']}（有告警）")
        if failed:
            return 2
        if getattr(args, "strict", False) and warned:
            return 2
        return 0

    name = args.artifact
    status, record = load_status(settings, name)
    if status == "corrupt":
        print(f"[specflow] 溯源记录损坏，无法解析：{name}", file=sys.stderr)
        return 2
    if record is None:
        print(f"[specflow] 无溯源记录：{name}", file=sys.stderr)
        return 2

    if action == "show":
        history = load_history(settings, name)
        if args.json:
            print(
                json.dumps(
                    {**record.to_dict(), "history_entries": len(history)},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(
                f"[specflow] {name} ｜ v{record.artifact_version or '?'} ｜ hash={record.artifact_hash} "
                f"｜ 生成时间={record.created_at}"
            )
            print(
                f"  签发：key_id={record.key_id or '（旧格式）'} ｜ stage={record.stage or '—'} "
                f"｜ 历史 {len(history)} 条"
            )
            print(f"  调用 {len(record.calls)} 次：")
            for call in record.calls:
                print(
                    f"    - {call.model} [{call.mode}] {call.scenario or '—'} "
                    f"round={call.round} prompt_fp={call.prompt_fingerprint} req={call.request_id}"
                )
        return 0

    # verify
    expected: str | None = None
    artifact = ArtifactStore(settings).load_or_none(name)
    if artifact is not None:
        expected = artifact.hash
    result = verify(
        settings,
        name,
        expected_hash=expected,
        expected_version=getattr(args, "version", None),
    )
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(f"[specflow] {name} 溯源校验：{'PASS' if result.ok else 'FAIL'}")
        print(
            f"  签名={'OK' if result.signature_ok else 'FAIL'} ｜ "
            f"哈希={'未比对' if result.hash_ok is None else ('OK' if result.hash_ok else 'FAIL')} ｜ "
            f"密钥={'已找到' if result.key_known else '缺失'}（{result.key_id or '—'}）"
        )
        for reason in result.reasons:
            print(f"    ✗ {reason}")
        for warning in result.warnings:
            print(f"    ! {warning}")
    if not result.ok:
        return 2
    if getattr(args, "strict", False) and result.warnings:
        return 2
    return 0


def cmd_migrate(args: argparse.Namespace, settings: Settings) -> int:
    """数据 schema 迁移：检查 / 预演 / 执行（M1，可回滚）。

    退出码语义（对齐 ADR-010）：
    - 0：已最新，或迁移成功（`--dry-run` 返回 0——预演成功本身不是失败）
    - 2：`--check` 发现未完成迁移（CI 门禁用）
    - 3：数据版本高于程序（`SchemaVersionError`，需人工决策，不重试）
    """
    from specflow.errors import SchemaVersionError
    from specflow.migrations import apply, detect

    if args.check and (args.dry_run or args.to is not None):
        print("[specflow] --check 是只读模式，不能与 --dry-run / --to 同时使用。", file=sys.stderr)
        return 1

    if args.check:
        detection = detect(settings)
        if detection.blocked:
            raise SchemaVersionError(detection.blocked, hint="升级程序，或从 .spec/backup/ 恢复旧数据。")
        if args.json:
            print(json.dumps(detection.to_dict(), ensure_ascii=False, indent=2))
        elif not any(detection.exists.values()):
            # 空/未初始化仓库不能报"v2 已是最新"——那是把一个不存在的事实说成结论
            print("[specflow] 未发现 .spec 数据文件（未初始化），无需迁移。")
        elif detection.pending:
            first = detection.pending[0]["from"]
            last = detection.pending[-1]["to"]
            print(f"[specflow] 数据版本：v{first} → v{last}（待迁移 {len(detection.pending)} 步）")
            for step in detection.pending:
                print(f"  {step['from']}→{step['to']} {step['summary']}")
            print("  执行：specflow migrate（会先备份到 .spec/backup/）")
        else:
            print(f"[specflow] 数据版本 v{detection.repo_version}，已是最新。")
        return 2 if detection.pending else 0

    report = apply(settings, dry_run=args.dry_run, to_version=args.to)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif report["status"] == "up-to-date":
        print(f"[specflow] 数据版本 v{report['repo_version']}，无需迁移（no-op，未写盘）。")
    elif report["status"] == "dry-run":
        print(
            f"[specflow] 预演：v{report['repo_version']} → v{report['target']}"
            f"（{len(report['steps'])} 步，未写盘）"
        )
        for step in report["steps"]:
            print(f"  {step['from']}→{step['to']} {step['summary']}")
        print(f"  预计变更 {len(report['changes'])} 处：")
        for item in report["changes"][:20]:
            print(f"    - {item}")
        if len(report["changes"]) > 20:
            print(f"    …… 其余 {len(report['changes']) - 20} 处略")
        print("  确认后执行：specflow migrate")
    else:
        print(
            f"[specflow] 已迁移：v{report['repo_version']} → v{report['target']}"
            f"（{len(report['steps'])} 步，{len(report['changes'])} 处变更）"
        )
        for step in report["steps"]:
            print(f"  {step['from']}→{step['to']} {step['summary']}")
        if report.get("backup"):
            print(f"  备份：{report['backup']}（回滚：把其中文件拷回 .spec/ 对应位置）")

    return 0


def cmd_metrics(args: argparse.Namespace, settings: Settings) -> int:
    """可观测性出口：Prometheus 文本（供采集端直读）或 JSON 快照（供排障）。

    指标是**进程内**的：CLI 每次调用都是新进程，因此这里看到的是本次进程
    累积的值（通常只有 doctor 这类自检会产生 0 值）。要看历史趋势请用 `specflow slo`
    或直接读 `.spec/metrics/stage-events-*.jsonl`。
    """
    from specflow.observability import get_registry, render_prometheus

    if args.format == "json":
        payload = {"metrics": get_registry().snapshot()}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(render_prometheus(), end="")
    return 0


def cmd_cost(args: argparse.Namespace, settings: Settings) -> int:
    """成本计量与预算闸（批次 B）：status / report / pricing 三视图。"""
    from specflow.costs import (
        AGGREGATE_FIELDS,
        Budget,
        CostLedger,
        aggregate,
        evaluate_budget,
        load_price_table,
        price_table_template,
    )

    action = getattr(args, "cost_action", "status") or "status"
    want_json = bool(getattr(args, "json", False))
    ledger = CostLedger(settings.spec_dir, currency=settings.cost_currency)
    budget = Budget(
        daily=float(settings.cost_budget_daily),
        monthly=float(settings.cost_budget_monthly),
        currency=settings.cost_currency,
    )

    if action == "pricing":
        table = load_price_table(settings)
        if args.write_example:
            target = settings.spec_dir / "pricing.json"
            if target.exists() and not args.force:
                print(f"[specflow] 价格表已存在，未覆盖：{target}（用 --force 覆盖）")
                return 0
            target.parent.mkdir(parents=True, exist_ok=True)
            dump_json(target, price_table_template(settings.cost_currency))
            print(f"[specflow] 已写出价格表模板：{target}")
            print("  下一步：把每个模型的 prompt_per_1k / completion_per_1k 填成合同价，并写上 updated_at。")
            print("  未定价的模型只记 token 不记金额——报表会标为未定价，预算对它不生效。")
            return 0
        payload = table.to_dict()
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            if not table.configured:
                print("价格表：未配置（只记 token，不记金额，预算无法生效）")
                print(f"  期望路径：{settings.spec_dir / 'pricing.json'}")
                print("  生成模板：specflow cost pricing --write-example")
            else:
                print(
                    f"价格表：{table.source}（货币 {table.currency}，"
                    f"updated_at={table.updated_at or '未标注'}）"
                )
                for name, price in sorted(table.models.items()):
                    print(f"  {name:<28} 输入 {price.prompt:g}/1K   输出 {price.completion:g}/1K")
                if table.wildcard is not None:
                    print(
                        f"  {'* (其余模型)':<28} 输入 {table.wildcard.prompt:g}/1K   "
                        f"输出 {table.wildcard.completion:g}/1K"
                    )
                if not table.updated_at:
                    print("  提示：未标注 updated_at，价格可能已过时——请核对后再据此决策。")
            for warning in table.warnings:
                print(f"  ! {warning}")
        return 0

    days = max(1, int(getattr(args, "days", 7) or 7))
    records, problems = ledger.entries(days=days)

    if action == "report":
        by = str(getattr(args, "by", "tenant") or "tenant")
        if by not in AGGREGATE_FIELDS:
            raise UsageError(f"--by 只支持 {', '.join(AGGREGATE_FIELDS)}，收到 {by}")
        rows = aggregate(records, by)
        total_amount = sum(row["amount"] for row in rows)
        total_calls = sum(row["calls"] for row in rows)
        total_unpriced = sum(row["unpriced_calls"] for row in rows)
        if want_json:
            print(
                json.dumps(
                    {
                        "by": by,
                        "days": days,
                        "currency": settings.cost_currency,
                        "rows": rows,
                        "total_amount": round(total_amount, 6),
                        "total_calls": total_calls,
                        "unpriced_calls": total_unpriced,
                        "problems": problems,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        print(f"成本报表 · 按 {by} 聚合 · 最近 {days} 天（货币 {settings.cost_currency}）")
        if not rows:
            print(
                "  没有账单记录：跑一个阶段后就会有（`specflow cost report` 读 .spec/metrics/cost-*.jsonl）"
            )
            return 0
        header = f"  {'':<22}{'调用':>6}{'输入token':>12}{'输出token':>12}{'金额':>12}{'未定价':>8}"
        print(header)
        for row in rows:
            print(
                f"  {row['key'][:22]:<22}{row['calls']:>6}{row['prompt_tokens']:>12}"
                f"{row['completion_tokens']:>12}{row['amount']:>12.4f}{row['unpriced_calls']:>8}"
            )
        print(
            f"  {'合计':<22}{total_calls:>6}"
            f"{sum(row['prompt_tokens'] for row in rows):>12}"
            f"{sum(row['completion_tokens'] for row in rows):>12}"
            f"{total_amount:>12.4f}{total_unpriced:>8}"
        )
        for problem in problems:
            print(f"  ! 账本告警：{problem}")
        return 0

    # ---- status ----
    decision = evaluate_budget(records, budget, 0.0)
    billable = [record for record in records if record.billable]
    cached = [record for record in records if record.cached]
    unpriced = [record for record in billable if not record.priced]
    table = load_price_table(settings)
    over = budget.enabled and (
        (budget.daily > 0 and decision.spent_today >= budget.daily)
        or (budget.monthly > 0 and decision.spent_month >= budget.monthly)
    )

    if want_json:
        print(
            json.dumps(
                {
                    "tenant": settings.tenant,
                    "currency": settings.cost_currency,
                    "spent_today": round(decision.spent_today, 6),
                    "spent_month": round(decision.spent_month, 6),
                    "daily_limit": budget.daily,
                    "monthly_limit": budget.monthly,
                    "budget_enabled": budget.enabled,
                    "over_budget": over,
                    "calls": len(records),
                    "billable_calls": len(billable),
                    "cached_calls": len(cached),
                    "unpriced_calls": len(unpriced),
                    "pricing": table.to_dict(),
                    "problems": problems,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        today = records[-1].day if records else ""
        print(f"成本状态 · {today or '暂无记录'}（租户 {settings.tenant}，货币 {settings.cost_currency}）")
        if budget.daily > 0:
            left = budget.daily - decision.spent_today
            print(f"  今日  {decision.spent_today:>10.4f} / {budget.daily:.2f}   剩余 {left:.4f}")
        else:
            print(f"  今日  {decision.spent_today:>10.4f} / 未设日预算（不阻断）")
        if budget.monthly > 0:
            left = budget.monthly - decision.spent_month
            print(f"  本月  {decision.spent_month:>10.4f} / {budget.monthly:.2f}   剩余 {left:.4f}")
        else:
            print(f"  本月  {decision.spent_month:>10.4f} / 未设月预算（不阻断）")
        print(
            f"  调用  {len(records)} 次（计费 {len(billable)} / 缓存命中 {len(cached)} / 未定价 {len(unpriced)}）"
        )
        print(f"  账本  {ledger.dir}")
        if table.configured:
            print(f"  价格表 {table.source}（updated_at={table.updated_at or '未标注'}）")
        else:
            print("  价格表 未配置：只记 token 不记金额（specflow cost pricing --write-example）")
        if unpriced:
            print(f"  ! {len(unpriced)} 次计费调用未定价，金额未计入，预算对其不生效")
        if over:
            print("  ! 已达预算上限：下一次 live 调用会被前置阻断（退出码 2）")
        for problem in problems:
            print(f"  ! 账本告警：{problem}")

    if getattr(args, "fail_on_budget", False) and over:
        return 2
    return 0


def cmd_backup(args: argparse.Namespace, settings: Settings) -> int:
    """整仓快照：`.spec/` → zip（可 cron 调度，带 sha256 与轮转）。"""
    from specflow.backup import create_snapshot, list_snapshots, snapshot_dir

    out = Path(args.out).expanduser() if getattr(args, "out", None) else None
    if getattr(args, "list", False):
        rows = list_snapshots(snapshot_dir(settings, out))
        if getattr(args, "json", False):
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        elif not rows:
            print("没有快照：执行 specflow backup 生成第一份")
        else:
            print(f"快照 {len(rows)} 份")
            for row in rows:
                print(f"  {Path(row['path']).name}  {row['bytes'] / 1024:.1f} KB  {row['modified']}")
        return 0

    result = create_snapshot(
        settings,
        out=out,
        keep=int(getattr(args, "keep", 5) or 0),
        include_traces=bool(getattr(args, "include_traces", False)),
    )
    if getattr(args, "json", False):
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    elif result.path is None:
        print(f"[specflow] 备份未生成：{'；'.join(result.skipped) or '未知原因'}")
    else:
        print(f"快照已生成：{result.path}")
        print(f"  文件 {result.files} 个 / {result.bytes / 1024:.1f} KB ｜ sha256 {result.sha256[:16]}…")
        if result.pruned:
            print(f"  轮转删除 {len(result.pruned)} 份旧快照：{'、'.join(result.pruned)}")
        for item in result.skipped:
            print(f"  ! 跳过：{item}")
        print(f"  恢复：{result.to_dict()['restore']}")
    return 0


def cmd_retention(args: argparse.Namespace, settings: Settings) -> int:
    """数据生命周期（批次 C）：audit 盘点 / purge 软删 / trash 回收站。"""
    from specflow.retention import (
        audit,
        empty_trash,
        purge,
        render_audit,
        render_purge,
        render_trash,
        trash_entries,
    )

    action = getattr(args, "retention_action", "audit") or "audit"
    want_json = bool(getattr(args, "json", False))

    if action == "purge":
        names = list(getattr(args, "name", None) or [])
        result = purge(
            settings,
            names=names or None,
            confirm=bool(getattr(args, "confirm", False)),
            actor=str(getattr(args, "as_user", "") or ""),
            reason=str(getattr(args, "reason", "") or ""),
        )
        if want_json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(render_purge(result))
        if not result["confirmed"] and result["targets"]:
            return 0
        return 0

    if action == "trash":
        if getattr(args, "empty", False):
            # 注意不能用 `x or 30`：--older-than 0 是合法值（清空全部），falsy 会被悄悄改成 30
            older = getattr(args, "older_than", 30)
            result = empty_trash(
                settings,
                older_than=30 if older is None else int(older),
                confirm=bool(getattr(args, "confirm", False)),
                shred=bool(getattr(args, "shred", False)),
            )
            if want_json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            elif not result["confirmed"]:
                print(
                    f"将清空 {len(result['batches'])} 个批次（{result['bytes'] / 1024:.1f} KB，"
                    f"超过 {result['older_than']} 天）{'，覆写后删除' if result['shred'] else ''}；"
                    "加 --confirm 执行"
                )
            else:
                print(f"已清空 {len(result['removed'])} 个批次：{'、'.join(result['removed']) or '-'}")
            return 0
        entries = trash_entries(settings)
        if want_json:
            print(json.dumps(entries, ensure_ascii=False, indent=2))
        else:
            print(render_trash(entries))
        return 0

    report = audit(settings)
    if want_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_audit(report))
    if getattr(args, "fail_on_expired", False) and report["expired"]:
        return 2
    return 0


def cmd_slo(args: argparse.Namespace, settings: Settings) -> int:
    """SLO 与错误预算：只观测，不阻断；`--fail-on-miss` 供 CI 显式启用门禁。"""
    from specflow.slo import evaluate

    days = max(1, int(args.days))
    report = evaluate(settings, window_days=days)
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(report.render())
    if args.fail_on_miss and report.all_met is False:
        return 2
    return 0


def cmd_auth_revoke(args: argparse.Namespace, settings: Settings) -> int:
    from specflow.enterprise.runtime import maybe_runtime

    runtime = maybe_runtime(settings)
    if runtime is None:
        raise UsageError("撤销身份令牌需要 SPECFLOW_ENTERPRISE=1（企业级配置档）")
    identity = runtime.identity_for(settings)
    runtime.authorize(identity, "identity:revoke", resource=args.jti)
    record = runtime.registry.revoke(
        args.jti, by=args.as_user or identity.subject or settings.owner, reason=args.reason
    )
    runtime.audit.emit(
        action="identity.revoke",
        actor=record["revoked_by"],
        roles=identity.roles,
        resource=args.jti,
        detail={"reason": record["reason"]},
    )
    print(f"[specflow] 已撤销 jti={args.jti}（原因：{record['reason'] or '未说明'}）")
    return 0


def cmd_auth_rotate(args: argparse.Namespace, settings: Settings) -> int:
    from specflow.enterprise.runtime import maybe_runtime

    runtime = maybe_runtime(settings)
    if runtime is None:
        raise UsageError("轮换签名密钥需要 SPECFLOW_ENTERPRISE=1（企业级配置档）")
    identity = runtime.identity_for(settings)
    runtime.authorize(identity, "identity:rotate", resource="identity.key")
    kid = runtime.registry.rotate()
    runtime.audit.emit(
        action="identity.rotate",
        actor=args.as_user or identity.subject or settings.owner,
        roles=identity.roles,
        resource="identity.key",
        detail={"new_kid": kid, "key_count": len(runtime.registry.secrets())},
    )
    print(f"[specflow] 签名密钥已轮换：active={kid}（旧密钥保留用于验签）")
    return 0


def main(argv: Sequence[str] | None = None, *, settings: Settings | None = None) -> int:
    _harden_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        active = settings or _settings_for(args)
        from specflow.enterprise.runtime import bind_request

        bind_request(active, explicit=getattr(args, "as_user", None))
        result = args.func(args, active)
        return int(result or 0)
    except SpecflowError as exc:
        print(f"[specflow] {exc.render()}", file=sys.stderr)
        return exc.exit_code
    except BrokenPipeError:  # pragma: no cover - 终端管道
        return 0
    except Exception as exc:
        print(
            f"[specflow] 未预期错误：{type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        if os.environ.get("SPECFLOW_DEBUG") == "1":
            traceback.print_exc()
        else:
            print("  需要堆栈时设置 SPECFLOW_DEBUG=1 后重跑。", file=sys.stderr)
        return 1


def entrypoint() -> None:  # console_scripts 入口
    raise SystemExit(main(sys.argv[1:]))


def _harden_stdio() -> None:
    """Windows GBK 控制台下避免因个别符号（如 ✓）抛 UnicodeEncodeError。

    保留原有编码，只把不可编码字符替换成 '?'；重定向/管道场景同样安全。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):  # pragma: no cover - 非常规流
            pass


def _settings_for(args: argparse.Namespace) -> Settings:
    target = getattr(args, "target", None)
    return Settings.load(target)


# ---------------------------------------------------------------------- #
# init
# ---------------------------------------------------------------------- #
def cmd_init(args: argparse.Namespace, settings: Settings) -> int:
    from specflow.engine.state import State, StateStore
    from specflow.migrations import CURRENT_SCHEMA
    from specflow.util import now_iso

    settings.ensure_spec_dirs()
    store = StateStore(settings.state_path)
    if not settings.state_path.exists():
        store.save(State(owner=settings.owner, updated_at=now_iso()))
    elif args.force:
        # --force 是"重建"语义：跳过 CAS 校验，否则已有 revision 会让重建必然冲突
        store.save(State(owner=settings.owner, updated_at=now_iso()), force=True)
    if not settings.artifacts_index_path.exists() or args.force:
        dump_json(
            settings.artifacts_index_path,
            {"schema_version": CURRENT_SCHEMA, "generated_at": now_iso(), "artifacts": {}, "files": {}},
        )

    hooks_target = settings.project_dir / "hooks.json"
    hooks_source = settings.platform_root / "hooks.json"
    if not hooks_source.exists():
        hooks_source = settings.package_dir / "hooks.json"
    if (not hooks_target.exists() or args.force) and hooks_source.exists():
        hooks_target.write_text(read_text(hooks_source), encoding="utf-8", newline="\n")

    agents = settings.project_dir / "AGENTS.md"
    if not agents.exists() or args.force:
        agents.write_text(
            _MINIMAL_AGENTS.format(repo=settings.project_dir.name, stamp=now_iso()[:10]),
            encoding="utf-8",
            newline="\n",
        )

    _append_gitignore(settings.project_dir)

    print(f"[specflow] init 完成：{settings.project_dir}")
    print(f"  .spec/            {settings.spec_dir.name}/ (artifacts/traces/locks/backup/index)")
    print(f"  hooks.json        {(settings.project_dir / 'hooks.json').exists()}")
    if not (settings.project_dir / "hooks.json").exists():
        print(
            "  ! hooks.json 未写入：模板缺失（安装包可能未包含 hooks.json；可用 pip install -e . 从源码安装）"
        )
    print("  AGENTS.md         已就绪（v0.1 初版）")
    print("下一步：specflow run \"/project-init\"")
    return 0


def _append_gitignore(project_dir: Path) -> None:
    path = project_dir / ".gitignore"
    entries = [".spec/traces/", ".spec/locks/", ".spec/cache/", ".env", ".demo/", "__pycache__/"]
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    missing = [entry for entry in entries if entry not in existing.splitlines()]
    if not missing:
        return
    prefix = "" if not existing or existing.endswith("\n") else "\n"
    header = "" if existing else "# specflow\n"
    path.write_text(existing + prefix + header + "\n".join(missing) + "\n", encoding="utf-8", newline="\n")


# ---------------------------------------------------------------------- #
# run
# ---------------------------------------------------------------------- #
def cmd_run(args: argparse.Namespace, settings: Settings) -> int:
    from specflow.artifacts.indexer import Indexer
    from specflow.artifacts.store import ArtifactStore
    from specflow.engine.runner import StageRunner
    from specflow.engine.stages import get_stage, load_stages
    from specflow.llm import get_llm
    from specflow.platforms import get_platform

    words = _split_words(args.words)
    if not words:
        raise UsageError('用法：specflow run "/<阶段命令> [参数]"，例如 run "/plan-task"')
    command = words[0]
    if not command.startswith("/"):
        command = "/" + command
    stage = get_stage(command)
    if stage is None:
        available = "、".join(load_stages(settings.skills_dir).keys())
        raise UsageError(f"未知阶段命令：{command}\n可用命令：{available}")

    positionals, flags = parse_kv_flags(words[1:])
    run_args = _run_args(stage.slug, positionals, flags)
    runner = StageRunner(
        settings,
        ArtifactStore(settings),
        _state_store(settings),
        Indexer(settings),
        get_llm(settings),
        get_platform(settings),
    )
    result = runner.run(stage, run_args)
    _print_run_result(result)
    return result.exit_code


def _run_args(slug: str, positionals: list[str], flags: dict[str, Any]) -> dict[str, Any]:
    file_arg = flags.get("file")
    if file_arg is None and positionals:
        file_arg = positionals[0]
    return {
        "file": file_arg,
        "doc": flags.get("doc"),
        "scope": flags.get("scope"),
        "note": flags.get("note"),
        "task": flags.get("task"),
        "all": bool(flags.get("all")),
        "max_hours": flags.get("max_hours", 4),
        "skip_rpc": bool(flags.get("skip_rpc")),
        "fixture": flags.get("fixture"),
        "dry_run": bool(flags.get("dry_run")),
        "force": bool(flags.get("force")),
        "slug": slug,
    }


def _print_run_result(result: Any) -> None:
    print(result.summary)
    for name in result.artifacts:
        print(f"  产物：.spec/artifacts/{name}")
    for line in (result.details or {}).get("notes", []):
        print(f"  {line}")


def _split_words(words: list[str]) -> list[str]:
    if len(words) == 1 and " " in words[0].strip():
        return words[0].split()
    return list(words)


def _state_store(settings: Settings):
    from specflow.engine.state import StateStore

    return StateStore(settings.state_path)


# ---------------------------------------------------------------------- #
# status
# ---------------------------------------------------------------------- #
def cmd_status(args: argparse.Namespace, settings: Settings) -> int:
    from specflow.engine.status import collect_status, render_status

    report = collect_status(settings, check=args.check)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_status(report))
    return 0 if report.get("ok", True) else 2


# ---------------------------------------------------------------------- #
# gate
# ---------------------------------------------------------------------- #
def cmd_gate(args: argparse.Namespace, settings: Settings) -> int:
    from specflow.engine.actions import gate_action
    from specflow.identity import resolve_operator

    result = gate_action(
        settings,
        action=args.action,
        name=args.name,
        by=resolve_operator(settings, args.as_user),
        note=args.note,
    )
    print(result["summary"])
    return 0


# ---------------------------------------------------------------------- #
# hook
# ---------------------------------------------------------------------- #
def cmd_hook(args: argparse.Namespace, settings: Settings) -> int:
    from specflow.hooks.manager import run_hook

    return run_hook(args.event, settings)


# ---------------------------------------------------------------------- #
# doctor
# ---------------------------------------------------------------------- #
def cmd_doctor(args: argparse.Namespace, settings: Settings) -> int:
    from specflow.doctor import run_doctor

    report = run_doctor(settings)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(report["rendered"])
    return 0 if report["ok"] else 1


# ---------------------------------------------------------------------- #
# restore / unlock
# ---------------------------------------------------------------------- #
def cmd_web(args: argparse.Namespace, settings: Settings) -> int:
    from specflow.web import serve

    target = getattr(args, "project", None)
    if target:
        settings = Settings.load(target)
    serve(
        settings,
        host=args.host,
        port=args.port,
        open_browser=args.open,
        allow_remote=getattr(args, "allow_remote", False),
        token=getattr(args, "token", None),
    )
    return 0


def cmd_restore(args: argparse.Namespace, settings: Settings) -> int:
    from specflow.artifacts.store import ArtifactStore
    from specflow.engine.state import StateStore

    store = ArtifactStore(settings)
    artifact = store.restore(args.name, args.version)
    # 回滚后同步 state 的 hash/版本，避免 status --check 把"人工回滚"误报为 tampered。
    state_store = StateStore(settings.state_path)
    state = state_store.load()
    state.record_artifact(
        artifact.name,
        artifact.version,
        artifact.hash,
        artifact.status,
        str(artifact.meta.get("stage") or ""),
    )
    state_store.save(state)
    print(f"[specflow] 已回滚 {artifact.name} 到 v{artifact.version}（hash {artifact.hash}）")
    return 0


def cmd_rewind(args: argparse.Namespace, settings: Settings) -> int:
    from specflow.engine.rewind import apply_rewind, plan_rewind
    from specflow.identity import resolve_operator

    if args.dry_run:
        plan = plan_rewind(settings, args.stage)
        if args.json:
            print(json.dumps(plan.to_dict(), ensure_ascii=False, indent=2))
            return 0
        if plan.noop:
            print(f"[specflow] 已在 {plan.target}（{plan.command}），无需回退。")
            return 0
        print(f"[specflow] 计划回退 {plan.current} → {plan.target}（{plan.command} {plan.title}）")
        for item in plan.items:
            print(f"  - {item.name}：{item.status} → draft（{item.stage}）")
        if plan.gates:
            print(f"  人门重置 pending：{', '.join(plan.gates)}")
        if plan.missing:
            print(f"  尚未生成的产物：{', '.join(plan.missing)}")
        print("  （--dry-run，未写盘）")
        return 0

    result = apply_rewind(
        settings,
        args.stage,
        by=resolve_operator(settings, args.as_user),
        reason=args.reason,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(result["summary"])
    return 0


def cmd_unlock(args: argparse.Namespace, settings: Settings) -> int:
    stem = Path(args.name).stem
    lock_path = settings.locks_dir / f"{stem}.lock"
    if not lock_path.exists():
        print(f"[specflow] 没有残留锁：{lock_path.name}")
        return 0
    info = load_json(lock_path, {}) or {}
    if not args.force:
        raise NeedsHuman(
            f"{args.name} 正被持有：owner={info.get('owner')} pid={info.get('pid')} "
            f"expire_at={info.get('expire_at')}；确认后加 --force 清理。"
        )
    stale = lock_path.with_suffix(f".lock.stale.{int(__import__('time').time())}")
    lock_path.replace(stale)
    print(f"[specflow] 已清理残留锁（owner={info.get('owner')} pid={info.get('pid')}），留证：{stale.name}")
    return 0
