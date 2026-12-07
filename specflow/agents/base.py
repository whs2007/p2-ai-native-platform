"""Agent 基础设施：上下文、结果、消息构造与写入范围校验（docs/07 §5.8）。

依赖方向：`agents` 可以 import `llm` / `errors` / `util` / `output_schemas`，
不得 import `engine.runner` / `hooks.manager`；对 `hooks.rules` 只在写入路径时需要，
因此用延迟 import + 本地兜底，保证 T2 未就绪时本模块可单独测试。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from specflow.errors import GateBlocked, LLMError, UsageError
from specflow.llm.base import LLMClient
from specflow.util import is_test_file

__all__ = [
    "AgentContext",
    "AgentResult",
    "BaseAgent",
    "ScopeDecision",
    "artifact_brief",
    "artifact_section",
    "check_scope",
    "ensure_scope",
    "index_existing_files",
    "normalize_rel_path",
    "stack_payload",
    "stack_scenario",
    "task_file_set",
]


# ---------------------------------------------------------------------- #
# 数据结构
# ---------------------------------------------------------------------- #
@dataclass
class AgentContext:
    """单个 TDD 任务的完整上下文（角色之间只交换结构化 JSON）。"""

    project_dir: Path
    task: dict[str, Any]
    tasks: list[dict[str, Any]]
    design_brief: str
    domain_rules: str
    repo_brief: str
    plan: dict[str, Any] | None = None
    failure_items: list[dict[str, Any]] = field(default_factory=list)
    round: int = 1
    # 任务 files[] 里**已经存在**的文件内容（截断）。没有它，模型改既有桩函数时
    # 看不到原签名与 docstring 约定，test_writer 与 executor 会各写一套契约——
    # live 实测就是这么红的（import_plans(list) vs import_plans(str)）。
    existing_files: list[dict[str, str]] = field(default_factory=list)


@dataclass
class AgentResult:
    data: dict[str, Any]
    usage: dict[str, int]
    model: str


@dataclass(frozen=True)
class ScopeDecision:
    severity: str  # allow | deny
    rule_id: str
    reason: str
    rel: str


# ---------------------------------------------------------------------- #
# 路径与任务范围
# ---------------------------------------------------------------------- #
def normalize_rel_path(path: str | Path, project_dir: Path) -> str:
    """把模型返回的路径规范为仓库内相对 POSIX 路径；越界直接阻断。"""
    raw = str(path).strip().replace("\\", "/")
    if not raw:
        raise GateBlocked("写入路径为空，拒绝执行")
    candidate = Path(raw)
    project_resolved = Path(project_dir).resolve()
    if candidate.is_absolute():
        try:
            rel = candidate.resolve().relative_to(project_resolved).as_posix()
        except ValueError as exc:
            raise GateBlocked(
                f"写入路径越界：{raw} 不在仓库 {project_resolved} 内",
                reasons=[f"路径 {raw} 解析后超出 project_dir"],
                howto="只写当前任务 files[] 声明的仓库内相对路径。",
            ) from exc
    else:
        parts: list[str] = []
        for part in raw.split("/"):
            if part in {"", "."}:
                continue
            if part == "..":
                raise GateBlocked(
                    f"写入路径越界：{raw} 包含 '..'",
                    howto="只写当前任务 files[] 声明的仓库内相对路径。",
                )
            parts.append(part)
        rel = "/".join(parts)
    if not rel:
        raise GateBlocked(f"写入路径非法：{raw!r}")
    return rel


def task_file_set(task: Mapping[str, Any] | None) -> set[str]:
    """任务声明文件白名单（规范化为相对 POSIX 路径）。"""
    if not task:
        return set()
    raw = task.get("files") or []
    if isinstance(raw, str):
        raw = [raw]
    result: set[str] = set()
    for item in raw:
        if not item:
            continue
        normalized = str(item).replace("\\", "/").strip()
        while normalized.startswith("./"):
            normalized = normalized[2:]
        if normalized:
            result.add(normalized)
    return result


def _local_scope_decision(rel: str, task: Mapping[str, Any], role: str) -> ScopeDecision:
    """C-01 / C-02 / C-03 的本地兜底实现（hooks/rules.py 不可用或被跳过时）。"""
    allowed = task_file_set(task)
    task_id = str(task.get("id") or "?")
    if rel not in allowed:
        return ScopeDecision(
            "deny",
            "C-01",
            f"写入越界：{rel} 不在任务 {task_id} 的 files[] 内",
            rel,
        )
    # 测试/实现边界按**语言惯例**判定，不按 Python 专有命名：Go 的 plan_test.go
    # 与 Node 的 x.test.ts 都是测试文件。只认 test_*.py 会让非 Python 栈的 S5
    # 在 C-02 就被拦下（真踩过），而 executor 又能反过来改掉 *_test.go。
    if role == "test_writer":
        if is_test_file(rel):
            return ScopeDecision("allow", "C-00", "", rel)
        return ScopeDecision(
            "deny",
            "C-02",
            f"test_writer 只能写测试文件（test_*.py / *_test.go / *.test.*）：{rel}",
            rel,
        )
    if role == "executor" and is_test_file(rel):
        return ScopeDecision("deny", "C-03", f"executor 不得改写既有测试：{rel}", rel)
    return ScopeDecision("allow", "C-00", "", rel)


def _hook_scope_decision(
    rel: str, task: Mapping[str, Any], role: str, project_dir: Path
) -> ScopeDecision | None:
    """优先复用 T2 的 hooks.rules.check_path_scope；不可用时返回 None 走本地兜底。"""
    try:  # 延迟 import：并行开发期 hooks 可能尚不存在
        from specflow.hooks import rules as hook_rules
    except Exception:
        return None
    checker = getattr(hook_rules, "check_path_scope", None)
    if not callable(checker):
        return None
    try:
        hit = checker(
            Path(rel),
            task,
            role=role,
            project_dir=Path(project_dir),
            tasks_artifact=None,
        )
    except Exception:  # 规则实现未就绪/签名不符时退回本地判断，不阻断主流程
        return None
    severity = str(getattr(hit, "severity", "") or "")
    rule_id = str(getattr(hit, "rule_id", "") or "C-01")
    reason = str(getattr(hit, "reason", "") or "").strip()
    if severity == "deny":
        return ScopeDecision("deny", rule_id, reason or f"规则 {rule_id} 拒绝写入 {rel}", rel)
    if severity == "confirm":
        return ScopeDecision(
            "deny", rule_id, f"规则 {rule_id} 要求人工确认写入 {rel}（TDD 自动流程中按拒绝处理）", rel
        )
    return None


def check_scope(
    path: str | Path,
    *,
    task: Mapping[str, Any],
    role: str,
    project_dir: Path,
) -> ScopeDecision:
    """组合本地规则（保证契约语义）+ hooks.rules（T2 唯一事实源）。"""
    rel = normalize_rel_path(path, project_dir)
    local = _local_scope_decision(rel, task, role)
    if local.severity == "deny":
        return local
    external = _hook_scope_decision(rel, task, role, project_dir)
    if external is not None and external.severity == "deny":
        return external
    return local


def ensure_scope(path: str | Path, *, ctx: AgentContext, role: str) -> str:
    """校验写入范围；越界抛 GateBlocked，返回规范化相对路径。"""
    decision = check_scope(path, task=ctx.task, role=role, project_dir=ctx.project_dir)
    if decision.severity == "deny":
        raise GateBlocked(
            f"{role} 写入被规则 {decision.rule_id} 阻断：{decision.reason}",
            reasons=[f"{decision.rule_id}: {decision.reason}"],
            howto="把写入范围限制在 tasks.md 当前任务的 files[] 内后重试。",
        )
    return decision.rel


def stack_scenario(base: str, project_dir: Path) -> str:
    """按仓库测试栈给 mock 场景加后缀：`tdd-tests` → `tdd-tests-go`。

    为什么需要：mock 数据集是查表的，一张表只能演一种语言。Python 数据集
    （test_*.py + import_plans）落到 Go 仓库里既写不进去（C-02）也跑不过；
    按栈选数据集，mock 模式才能真实演示非 Python 栈的 S5。

    scenario 只被 mock 客户端用于查表，live 客户端完全不读它——因此对真实
    模型的行为零影响。Python/unknown 栈保持原名（现有数据集即 Python 演示）。
    """
    try:
        from specflow.execution.runners import detect_stack  # 延迟 import：避免模块级耦合

        name = detect_stack(Path(project_dir)).name
    except Exception:  # 探测失败不阻断主流程，退回原场景
        return base
    if name in {"go", "node"}:
        return f"{base}-{name}"
    return base


#: 各栈写给模型看的命名惯例。提示词里不能写死 pytest——那等于让 live 模型
#: 在 Go 仓库里产出 Python 测试（真实跑过一次，模型完全照做，然后一个用例都跑不了）。
_STACK_CONVENTIONS: dict[str, dict[str, str]] = {
    "python": {
        "test_file": "test_*.py（pytest 收集）",
        "source_suffix": ".py",
    },
    "go": {
        "test_file": "*_test.go（与实现同目录同 package，package 名必须一致）",
        "source_suffix": ".go",
    },
    "node": {
        "test_file": "*.test.mjs / *.test.js（node --test 收集）",
        "source_suffix": ".mjs / .js（与 package.json 的 type 一致）",
    },
    "unknown": {
        "test_file": "（未识别语言，按仓库既有惯例）",
        "source_suffix": "（未识别语言，按仓库既有惯例）",
    },
}


def stack_payload(project_dir: Path) -> dict[str, Any]:
    """给 Agent 的语言栈上下文：模型据此选语言与命名，不靠猜。

    「命名惯例」不够用——live 实测过一次：模型写 Go 时自作主张 `package main`，
    而仓库既有文件是 `package visitplan`，同目录两个包直接编译失败，三轮跑不动。
    因此这里把**仓库里已经存在的事实**（package 名、模块系统）一并给出去。
    """
    try:
        from specflow.execution.runners import detect_stack

        stack = detect_stack(Path(project_dir))
    except Exception:
        return {"name": "unknown", "evidence": "", "test_command": "", **_STACK_CONVENTIONS["unknown"]}
    conventions = _STACK_CONVENTIONS.get(stack.name, _STACK_CONVENTIONS["unknown"])
    payload: dict[str, Any] = {
        "name": stack.name,
        "evidence": stack.evidence,
        "test_command": " ".join(stack.test_command),
        **conventions,
    }
    if stack.name == "go":
        package = _existing_go_package(Path(project_dir))
        if package:
            payload["package"] = package
    elif stack.name == "node":
        payload["module_system"] = _node_module_system(Path(project_dir))
    return payload


def _existing_go_package(project_dir: Path) -> str:
    """仓库根目录既有 .go 文件的 package 名（跳过 *_test.go）；读不到返回空串。"""
    try:
        files = sorted(project_dir.glob("*.go"))
    except OSError:
        return ""
    for path in files:
        if path.name.endswith("_test.go") or not path.is_file():
            continue
        try:
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines()[:40]:
                matched = re.match(r"\s*package\s+([A-Za-z_]\w*)", line)
                if matched:
                    return matched.group(1)
        except OSError:
            continue
    return ""


def _node_module_system(project_dir: Path) -> str:
    """package.json 的 type 字段：module=ESM，commonjs（或缺省）=CJS。"""
    try:
        data = json.loads((project_dir / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "commonjs"
    return "module" if str(data.get("type") or "").lower() == "module" else "commonjs"


# ---------------------------------------------------------------------- #
# 上游产物摘要
# ---------------------------------------------------------------------- #
def artifact_brief(artifact: Any) -> str:
    """Artifact.summary() 的安全读取（兼容 T1 未就绪/仅传字符串的场景）。"""
    if artifact is None:
        return ""
    if isinstance(artifact, str):
        return artifact.strip()
    summary = getattr(artifact, "summary", None)
    try:
        text = summary() if callable(summary) else str(summary or "")
    except Exception:
        text = ""
    return str(text or "").strip()


def artifact_section(artifact: Any, *titles: str) -> str:
    """读取产物某个章节正文（忽略编号差异），失败回退摘要。"""
    if artifact is None:
        return ""
    body_reader = getattr(artifact, "section_body", None)
    if callable(body_reader):
        for title in titles:
            try:
                body = body_reader(title)
            except Exception:
                body = None
            if body and str(body).strip():
                return str(body).strip()
    return artifact_brief(artifact)


# ---------------------------------------------------------------------- #
# Agent 基类
# ---------------------------------------------------------------------- #
_JSON_RULE = (
    "只输出一个 JSON 对象：不要 Markdown 代码围栏、不要解释、不要在 JSON 前后加任何文字。"
    "只输出本阶段字段；不得输出其它阶段的章节（例如技术方案阶段不得输出任务拆解或实现代码）。"
)


class BaseAgent:
    """所有角色的基类：负责组装 messages、调用 LLM、解包 AgentResult。"""

    scenario: str = ""
    role: str = "agent"
    schema: Mapping[str, Any] | None = None

    def __init__(self, llm: LLMClient) -> None:
        self.llm = llm

    # ------------------------------------------------------------------ #
    def build_messages(self, ctx: AgentContext) -> list[dict[str, str]]:
        raise NotImplementedError

    def invoke(
        self,
        ctx: AgentContext,
        *,
        scenario: str | None = None,
        schema: Mapping[str, Any] | None = None,
        round: int | None = None,
    ) -> AgentResult:
        active_scenario = scenario or self.scenario
        if not active_scenario:
            raise UsageError(f"{type(self).__name__} 未配置 scenario")
        active_schema = schema if schema is not None else self.schema
        messages = self.build_messages(ctx)
        llm_round = ctx.round if round is None else round
        result = self.llm.complete(
            messages,
            schema=active_schema,
            scenario=active_scenario,
            round=llm_round,
        )
        data = result.data
        if data is None:
            raise LLMError(f"{active_scenario} 未返回结构化 JSON data")
        if not isinstance(data, dict):
            raise LLMError(f"{active_scenario} 返回的 data 必须是对象，实际是 {type(data).__name__}")
        return AgentResult(data=data, usage=dict(result.usage or {}), model=result.model)

    # ------------------------------------------------------------------ #
    def _messages(self, instruction: str, payload: Mapping[str, Any]) -> list[dict[str, str]]:
        system = f"你是 {self.role}。{instruction}\n\n{_JSON_RULE}"
        user = "本轮上下文（JSON）：\n" + json.dumps(payload, ensure_ascii=False, indent=2, default=str)
        return [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]

    @staticmethod
    def _context_payload(ctx: AgentContext) -> dict[str, Any]:
        return {
            "round": ctx.round,
            "stack": stack_payload(ctx.project_dir),
            "task": ctx.task,
            "tasks": ctx.tasks,
            "plan": ctx.plan,
            "failure_items": ctx.failure_items,
            "design_brief": ctx.design_brief,
            "domain_rules": ctx.domain_rules,
            "repo_brief": ctx.repo_brief,
            "existing_files": ctx.existing_files,
        }


# ---------------------------------------------------------------------- #
# 既有文件上下文
# ---------------------------------------------------------------------- #
_EXISTING_FILE_LIMITS = {"files": 6, "lines": 120, "chars": 6000}


def index_existing_files(project_dir: Path, task: Mapping[str, Any]) -> list[dict[str, str]]:
    """把任务 files[] 里已存在的文件读成上下文（每个截断，总数有界）。

    为什么必须有：`/add` 常常是**改写既有文件**（桩函数已声明签名、docstring 写着约定），
    只给一句任务描述时模型会自创接口。live 实测里 test_writer 写
    ``import_plans(List[List[str]])``、executor 写 ``import_plans(str)``，两条契约对不上，
    5 条用例三轮全红——不是模型不会写代码，是它没拿到「既有契约」这个事实。
    """
    out: list[dict[str, str]] = []
    for rel in sorted(task_file_set(task)):
        if len(out) >= _EXISTING_FILE_LIMITS["files"]:
            break
        path = Path(project_dir) / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines = text.splitlines()
        kept = lines[: _EXISTING_FILE_LIMITS["lines"]]
        truncated = len(lines) > len(kept)
        body = "\n".join(kept)
        if len(body) > _EXISTING_FILE_LIMITS["chars"]:
            body = body[: _EXISTING_FILE_LIMITS["chars"]]
            truncated = True
        out.append({"path": rel, "content": body, "truncated": "true" if truncated else "false"})
    return out
