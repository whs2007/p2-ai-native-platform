"""hooks 内部共享支撑：state 读取、阶段解析（含内置降级表与一致性自检）。

阶段元数据的唯一事实源是 `skills/<slug>/SKILL.md`（ADR-002），由
`engine.stages.load_stages` 解析。hook 是独立进程、必须冷启动可控，因此保留一份
内置降级表，但它的用途被严格收窄为：

1. **只用于展示与上下文注入**（阶段名、下一步命令、SessionStart 基线）；
2. **不参与门控判定**——契约不可用时 `UserPromptSubmit` 直接 `gate=skip` 并提示
   改用 `specflow run` 走 CLI 硬门控，绝不按内置表算出「通过」；
3. **漂移由 `verify_stage_defs()` 锁死**——逐字段比对 SKILL.md，doctor 与单测都会
   在表过时立刻报错；
4. 加载失败的原因通过 `last_stage_defs_error()` 暴露，不再 `except Exception` 静默吞掉。

内置表与 SKILL.md 冲突时**永远以 SKILL.md 为准**，且这种冲突本身视为缺陷。
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from specflow.errors import SpecflowError
from specflow.util import load_json


class StageDefsError(SpecflowError):
    """阶段契约不可用且调用方要求 fail-fast（strict 模式）。"""


#: 最近一次 `load_stage_defs` 的失败原因；成功加载后置回 None。
#: 用 thread-local 而非模块级全局，避免同一进程内多请求并发时互相覆盖（审计 P1-18）。
_LAST_LOAD_ERROR = threading.local()


def last_stage_defs_error() -> str | None:
    """返回最近一次阶段契约解析失败的原因（供 hook meta / doctor 诊断）。"""
    return getattr(_LAST_LOAD_ERROR, "value", None)


#: 内置降级表 = 9 份 SKILL.md 的逐字段镜像。任何字段改动都必须同步这里，
#: 否则 `verify_stage_defs()` / doctor / 单测会立刻报漂移。
#: requirements 语法：`artifact.md` 或 `artifact.md:approved`。
FALLBACK_STAGE_DEFS: tuple[dict[str, Any], ...] = (
    {
        "id": "S0A",
        "command": "/project-init",
        "slug": "project-init",
        "title": "项目初始化",
        "requires": (),
        "produces": ("repo-profile.md", "AGENTS.md"),
        "human_gate": None,
        "next": "S0B",
        "max_context_tokens": 3000,
    },
    {
        "id": "S0B",
        "command": "/domain-input",
        "slug": "domain-input",
        "title": "领域知识输入",
        "requires": ("AGENTS.md",),
        "produces": ("domain.md", "index.md"),
        "human_gate": None,
        "next": "S1",
        "max_context_tokens": 2500,
    },
    {
        "id": "S1",
        "command": "/prd-input",
        "slug": "prd-input",
        "title": "PRD 输入结构化",
        "requires": (),
        "produces": ("prd.md",),
        "human_gate": None,
        "next": "S2",
        "max_context_tokens": 3000,
    },
    {
        "id": "S2",
        "command": "/explore",
        "slug": "explore",
        "title": "代码探索",
        "requires": ("prd.md",),
        "produces": ("exploration.md",),
        "human_gate": None,
        "next": "S3",
        "max_context_tokens": 3000,
    },
    {
        "id": "S3",
        "command": "/tech-design",
        "slug": "tech-design",
        "title": "技术方案",
        "requires": ("exploration.md",),
        "produces": ("design.md",),
        "human_gate": None,
        "next": "S4",
        "max_context_tokens": 3000,
    },
    {
        "id": "S4",
        "command": "/plan-task",
        "slug": "plan-task",
        "title": "任务拆解",
        "requires": ("design.md:approved",),
        "produces": ("tasks.md",),
        "human_gate": "design",
        "next": "S5",
        "max_context_tokens": 2500,
    },
    {
        "id": "S5",
        "command": "/add",
        "slug": "add",
        "title": "TDD 实现",
        "requires": ("tasks.md",),
        "produces": ("tdd-plan.md", "tdd-report.md"),
        "human_gate": None,
        "next": "S6",
        "max_context_tokens": 2000,
    },
    {
        "id": "S6",
        "command": "/qa-validate",
        "slug": "qa-validate",
        "title": "质量验证",
        "requires": ("tdd-report.md:approved",),
        "produces": ("qa-report.md",),
        "human_gate": None,
        "next": "S7",
        "max_context_tokens": 1500,
    },
    {
        "id": "S7",
        "command": "/archive",
        "slug": "archive",
        "title": "归档与规则回灌",
        "requires": ("qa-report.md:approved",),
        "produces": ("archive-record.md", "index.md"),
        "human_gate": None,
        "next": None,
        "max_context_tokens": 2500,
    },
)

_FALLBACK_BY_COMMAND = {item["command"]: item for item in FALLBACK_STAGE_DEFS}
_FALLBACK_BY_SLUG = {item["slug"]: item for item in FALLBACK_STAGE_DEFS}
_FALLBACK_BY_ID = {item["id"]: item for item in FALLBACK_STAGE_DEFS}


# ---------------------------------------------------------------------- #
# state.json
# ---------------------------------------------------------------------- #
def load_state_dict(settings: Any) -> dict[str, Any]:
    """读 `.spec/state.json`；优先 T1 StateStore，缺失时直接读 JSON 降级。"""
    state_path = Path(settings.state_path)
    try:
        from specflow.engine.state import StateStore  # 延迟导入：避免 import 期硬依赖

        return StateStore(state_path).load().to_dict()
    except Exception:  # ImportError / 解析失败都降级为只读 JSON
        data = load_json(state_path, {})
        return data if isinstance(data, dict) else {}


def approved_artifacts(state: Mapping[str, Any] | None) -> set[str]:
    """从 state 里取 status=approved 的产物名。"""
    result: set[str] = set()
    if not isinstance(state, Mapping):
        return result
    artifacts = state.get("artifacts")
    if isinstance(artifacts, Mapping):
        for name, info in artifacts.items():
            if isinstance(info, Mapping) and info.get("status") == "approved":
                result.add(str(name))
    return result


def gate_status(state: Mapping[str, Any] | None, name: str) -> str:
    if not isinstance(state, Mapping):
        return "pending"
    gates = state.get("gates")
    if isinstance(gates, Mapping):
        info = gates.get(name)
        if isinstance(info, Mapping):
            return str(info.get("status") or "pending")
    return "pending"


# ---------------------------------------------------------------------- #
# 阶段解析
# ---------------------------------------------------------------------- #
def _norm_command(command: str) -> str:
    text = (command or "").strip()
    if not text:
        return ""
    return text if text.startswith("/") else f"/{text}"


def _def_from_stage(stage: Any) -> dict[str, Any]:
    requires = []
    for item in getattr(stage, "requires", ()) or ():
        artifact = getattr(item, "artifact", None)
        status = getattr(item, "status", None)
        if artifact is None:
            requires.append(str(item))
        elif status:
            requires.append(f"{artifact}:{status}")
        else:
            requires.append(str(artifact))
    produces = tuple(str(item) for item in (getattr(stage, "produces", ()) or ()))
    return {
        "id": str(getattr(stage, "id", "") or ""),
        "command": _norm_command(str(getattr(stage, "command", "") or "")),
        "slug": str(getattr(stage, "slug", "") or ""),
        "title": str(getattr(stage, "title", "") or ""),
        "requires": tuple(requires),
        "produces": produces,
        "human_gate": getattr(stage, "human_gate", None) or None,
        "next": getattr(stage, "next", None) or None,
        "max_context_tokens": int(getattr(stage, "max_context_tokens", 3000) or 3000),
    }


def _with_fallback(command: str) -> dict[str, Any] | None:
    normalized = _norm_command(command)
    defn = _FALLBACK_BY_COMMAND.get(normalized)
    if defn is None and normalized:
        defn = _FALLBACK_BY_SLUG.get(normalized.lstrip("/"))
    return dict(defn) if defn else None


def load_stage_defs(settings: Any, *, strict: bool = False) -> dict[str, dict[str, Any]]:
    """返回 `{command: {"obj": Stage|None, "def": dict}}`（优先 SKILL.md，降级内置表）。

    `strict=True` 时解析失败直接抛 `StageDefsError`（供自检 / 部署前校验使用）。
    默认仍降级以保证 hook 冷启动可用，但失败原因会记入 `_LAST_LOAD_ERROR`，
    且调用方必须把结果标为 `degraded` 并跳过门控判定。
    """
    defs: dict[str, dict[str, Any]] = {}
    try:
        from specflow.engine.stages import load_stages  # 延迟导入：T1 可能尚未就绪

        stages = load_stages(Path(settings.skills_dir))
        _LAST_LOAD_ERROR.value = None
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
        _LAST_LOAD_ERROR.value = reason
        if strict:
            raise StageDefsError(f"阶段契约加载失败：{reason}") from exc
        stages = None
    if stages:
        for command, stage in stages.items():
            defn = _def_from_stage(stage)
            key = defn["command"] or _norm_command(str(command))
            defs[key] = {"obj": stage, "def": defn}
    if defs:
        return defs
    return {item["command"]: {"obj": None, "def": dict(item)} for item in FALLBACK_STAGE_DEFS}


def _build_stage_object(defn: Mapping[str, Any]) -> Any | None:
    """用 engine.stages.Stage 数据类造一个降级 Stage（供 gate.check 使用）。"""
    try:
        from specflow.engine.stages import Requirement, Stage
    except Exception:
        return None
    requirements = []
    for raw in defn.get("requires") or ():
        text = str(raw)
        if ":" in text:
            artifact, status = text.split(":", 1)
            requirements.append(Requirement(artifact=artifact, status=status))
        else:
            requirements.append(Requirement(artifact=text))
    command = str(defn.get("command") or "")
    return Stage(
        id=str(defn.get("id") or ""),
        command=command,
        slug=str(defn.get("slug") or command.lstrip("/")),
        title=str(defn.get("title") or ""),
        requires=tuple(requirements),
        produces=tuple(str(item) for item in (defn.get("produces") or ())),
        human_gate=defn.get("human_gate") or None,
        max_context_tokens=int(defn.get("max_context_tokens") or 3000),
        skill_path=Path(defn.get("skill_path") or ""),
        next=defn.get("next") or None,
    )


def resolve_stage(settings: Any, command: str) -> tuple[Any | None, dict[str, Any] | None, bool]:
    """按命令找阶段：返回 (Stage 对象, 定义 dict, 是否降级)。

    优先 `engine.stages.load_stages` 的真实 Stage；不可用时用内置表造 Stage。
    都拿不到 Stage 对象时返回 (None, defn, True)，由调用方 fail-open。
    """
    defs = load_stage_defs(settings)
    normalized = _norm_command(command)
    entry = defs.get(normalized)
    degraded = False
    if entry is None:
        entry = defs.get(f"/{normalized.lstrip('/')}")
    if entry is None:
        defn = _with_fallback(normalized)
        if defn is None:
            return None, None, False
        entry = {"obj": None, "def": defn}
        degraded = True
    stage_obj = entry.get("obj")
    defn = entry.get("def") or {}
    if stage_obj is None:
        stage_obj = _build_stage_object(defn)
        degraded = True
    if stage_obj is None:
        return None, defn, True
    return stage_obj, defn, degraded


def resolve_stage_by_id(settings: Any, stage_id: str) -> tuple[Any | None, dict[str, Any] | None, bool]:
    """按 S0A..S7 找阶段（SessionStart 用）。"""
    defs = load_stage_defs(settings)
    for entry in defs.values():
        if str((entry.get("def") or {}).get("id") or "") == str(stage_id):
            defn = entry.get("def") or {}
            stage_obj = entry.get("obj") or _build_stage_object(defn)
            degraded = entry.get("obj") is None
            return stage_obj, defn, degraded
    defn = _FALLBACK_BY_ID.get(str(stage_id))
    if defn is None:
        return None, None, False
    defn = dict(defn)
    return _build_stage_object(defn), defn, True


def stage_defs_by_id(settings: Any) -> dict[str, dict[str, Any]]:
    """`{stage_id: defn}`，用于展示「下一步命令」。"""
    result: dict[str, dict[str, Any]] = {}
    for entry in load_stage_defs(settings).values():
        defn = entry.get("def") or {}
        stage_id = str(defn.get("id") or "")
        if stage_id:
            result[stage_id] = defn
    return result


def next_command(defs_by_id: Mapping[str, Mapping[str, Any]], stage_id: str | None) -> str | None:
    if not stage_id:
        return None
    defn = defs_by_id.get(str(stage_id))
    if not defn:
        return None
    following = defn.get("next")
    if not following:
        return None
    target = defs_by_id.get(str(following))
    if target and target.get("command"):
        return str(target["command"])
    return str(following)


# ---------------------------------------------------------------------- #
# 一致性自检：内置降级表 vs SKILL.md（唯一事实源）
# ---------------------------------------------------------------------- #
#: 参与逐字段比对的 Stage 契约字段；顺序即报告顺序。
_COMPARE_FIELDS: tuple[str, ...] = (
    "id",
    "command",
    "slug",
    "title",
    "requires",
    "produces",
    "human_gate",
    "next",
    "max_context_tokens",
)


def _norm_value(field: str, value: Any) -> Any:
    """归一化以便比较：空串与 None 等价；集合类保持顺序；token 预算转 int。"""
    if value is None or value == "":
        return None
    if field in {"requires", "produces"}:
        return tuple(str(item) for item in value)
    if field == "max_context_tokens":
        return int(value)
    return str(value)


def verify_stage_defs(
    skills_dir: Path,
    *,
    fallback: tuple[Mapping[str, Any], ...] | None = None,
) -> dict[str, Any]:
    """把内置降级表与 `SKILL.md` 的权威定义逐字段比对，返回漂移清单。

    这是「双事实源」张力的兜底：表仍然要保留（hook 冷启动需要），但任何漂移
    都会让 `doctor` 与单测立刻失败，而不是等到降级态悄悄放宽门控才被发现。

    返回 `{"ok", "checked", "drift", "error", "source"}`；`drift` 每项含
    `command / field / fallback / authoritative`。
    """
    table = tuple(fallback) if fallback is not None else FALLBACK_STAGE_DEFS
    result: dict[str, Any] = {
        "ok": False,
        "checked": 0,
        "drift": [],
        "error": None,
        "source": str(skills_dir),
    }
    try:
        from specflow.engine.stages import load_stages

        stages = load_stages(Path(skills_dir))
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result

    authoritative = {defn["command"]: defn for defn in (_def_from_stage(stage) for stage in stages.values())}
    mirrored = {str(item.get("command") or ""): dict(item) for item in table}
    result["checked"] = len(authoritative)

    for command in sorted(set(authoritative) | set(mirrored)):
        real, mirror = authoritative.get(command), mirrored.get(command)
        if real is None or mirror is None:
            result["drift"].append(
                {
                    "command": command,
                    "field": "<stage>",
                    "fallback": "存在" if mirror else "缺失",
                    "authoritative": "存在" if real else "缺失",
                }
            )
            continue
        for field in _COMPARE_FIELDS:
            expected = _norm_value(field, real.get(field))
            actual = _norm_value(field, mirror.get(field))
            if expected != actual:
                result["drift"].append(
                    {
                        "command": command,
                        "field": field,
                        "fallback": actual,
                        "authoritative": expected,
                    }
                )
    result["ok"] = not result["drift"] and not result["error"]
    return result
