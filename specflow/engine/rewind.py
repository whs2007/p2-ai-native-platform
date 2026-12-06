"""阶段级回退（rewind）：把流水线退回到指定阶段，重做该阶段及其下游。

与 `restore` 的区别：

- `restore`：单个产物回滚到 `.spec/backup` 里的旧版本，state 不动（内容回退）；
- `rewind`：判定"上游结论错了"，需要整段重做（流程回退）。

语义（docs/07 §5.4 的补充动作）：

1. `state.stage` 回退到目标阶段——只退不进，向前走请用 `specflow run`；
2. 目标阶段**及其下游**的产物降级 `draft`、清 `approved_by`（文件不删，保留证据）；
3. 相关人门重置 `pending`，路由失败计数清零，`needs_human` 复位；
4. 写 `stage.rewind` 审计事件 + 阶段事件流（SLO 可见）。

降级而非删除是有意的：代码与文档的历史必须在仓库里可追，靠状态机而不是 `rm` 保证重做。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from specflow.artifacts import schema as artifact_schema
from specflow.artifacts.store import ArtifactStore
from specflow.config import Settings
from specflow.engine.stages import Stage, load_stages
from specflow.engine.state import STAGE_ORDER, StateStore
from specflow.enterprise.context import correlation_id
from specflow.enterprise.runtime import maybe_runtime
from specflow.errors import IllegalTransition, UsageError
from specflow.observability import record_stage_event

#: 产物 → 人门名（`gates.<name>`）；未列出的产物按 stem 兜底
_GATE_FOR_ARTIFACT: dict[str, str] = {
    "design.md": "design",
    "tdd-report.md": "tdd",
    "qa-report.md": "qa",
}
#: 不走产物库的项目级文件（rewind 不动它们）
_PROJECT_LEVEL = {"AGENTS.md", "domain.md", "index.md"}
_STAGE_INDEX: dict[str, int] = {stage: index for index, stage in enumerate(STAGE_ORDER)}


@dataclass(frozen=True)
class RewindItem:
    """一个待降级的产物。"""

    name: str
    stage: str
    status: str

    def to_dict(self) -> dict[str, str]:
        return {"name": self.name, "stage": self.stage, "status": self.status}


@dataclass(frozen=True)
class RewindPlan:
    target: str
    command: str
    title: str
    current: str
    items: tuple[RewindItem, ...] = ()
    gates: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    noop: bool = False
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "command": self.command,
            "title": self.title,
            "current": self.current,
            "items": [item.to_dict() for item in self.items],
            "gates": list(self.gates),
            "missing": list(self.missing),
            "noop": self.noop,
        }


# ---------------------------------------------------------------------- #
# 目标解析
# ---------------------------------------------------------------------- #
def resolve_stage(settings: Settings, target: str) -> Stage:
    """接受 `S3` / `/tech-design` / `tech-design` 三种写法。"""
    raw = (target or "").strip()
    if not raw:
        raise UsageError("rewind 需要目标阶段：S3 / /tech-design / tech-design")
    stages = load_stages(settings.skills_dir)
    wanted = raw.lstrip("/").lower()
    for stage in stages.values():
        if wanted in {stage.id.lower(), stage.slug.lower(), stage.command.lstrip("/").lower()}:
            return stage
    options = " / ".join(f"{stage.id}({stage.command})" for stage in stages.values())
    raise UsageError(f"未知阶段：{target!r}（可选：{options}）")


def _affected(stages: Iterable[Stage], target_index: int) -> list[Stage]:
    return [stage for stage in stages if _STAGE_INDEX.get(stage.id, 0) >= target_index]


# ---------------------------------------------------------------------- #
# 只读计划
# ---------------------------------------------------------------------- #
def plan_rewind(settings: Settings, target: str) -> RewindPlan:
    """只读：算出要降级哪些产物、重置哪些门，不落盘。"""
    stage = resolve_stage(settings, target)
    state = StateStore(settings.state_path).load()
    current_index = _STAGE_INDEX.get(state.stage, 0)
    target_index = _STAGE_INDEX.get(stage.id, 0)
    if target_index == current_index:
        return RewindPlan(
            target=stage.id,
            command=stage.command,
            title=stage.title,
            current=state.stage,
            noop=True,
        )
    if target_index > current_index:
        raise IllegalTransition(
            f"当前位置 {state.stage}，不能 rewind 到更靠后的 {stage.id}；"
            f"前进请用 specflow run {stage.command}"
        )

    store = ArtifactStore(settings)
    stages = list(load_stages(settings.skills_dir).values())
    items: list[RewindItem] = []
    missing: list[str] = []
    gates: list[str] = []
    for affected in _affected(stages, target_index):
        for name in affected.produces:
            if name in _PROJECT_LEVEL or name.endswith("/") or name.startswith("templates"):
                continue
            if name not in artifact_schema.ARTIFACT_SCHEMAS:
                continue
            artifact = store.load_or_none(name)
            if artifact is None:
                missing.append(name)
                continue
            items.append(RewindItem(name=name, stage=affected.id, status=artifact.status))
            gate = _GATE_FOR_ARTIFACT.get(name) or name[: -len(".md")]
            if gate and gate not in gates:
                gates.append(gate)
    return RewindPlan(
        target=stage.id,
        command=stage.command,
        title=stage.title,
        current=state.stage,
        items=tuple(items),
        gates=tuple(gates),
        missing=tuple(missing),
    )


# ---------------------------------------------------------------------- #
# 执行
# ---------------------------------------------------------------------- #
def apply_rewind(
    settings: Settings,
    target: str,
    *,
    by: str,
    reason: str | None = None,
) -> dict[str, Any]:
    """按计划落盘：降级产物、重置门、回退阶段、写审计。"""
    plan = plan_rewind(settings, target)
    if plan.noop:
        return {
            "summary": f"[specflow] 已在 {plan.target}（{plan.command}），无需回退。",
            "plan": plan.to_dict(),
            "changed": False,
        }

    runtime = maybe_runtime(settings)
    if runtime is not None:
        runtime.authorize(runtime.identity_for(settings), "gate:review", resource="stage:rewind")

    store = ArtifactStore(settings)
    state_store = StateStore(settings.state_path)
    state = state_store.load()

    downgraded: list[str] = []
    for item in plan.items:
        artifact = store.set_status(item.name, "draft", owner=by, meta_overrides={"approved_by": ""})
        state.record_artifact(
            artifact.name,
            artifact.version,
            artifact.hash,
            artifact.status,
            str(artifact.meta.get("stage") or item.stage),
            approved_by="",
        )
        downgraded.append(item.name)

    for gate in plan.gates:
        state.record_gate(gate, "pending", by=by, note=reason or f"rewind to {plan.target}")
        state.clear_gate_failures(gate)

    state.stage = plan.target
    state.needs_human = False
    state.last_command = f"rewind {plan.target}"
    state_store.save(state)

    if runtime is not None:
        runtime.audit.emit(
            action="stage.rewind",
            actor=by,
            resource=plan.target,
            detail={
                "from": plan.current,
                "to": plan.target,
                "downgraded": downgraded,
                "gates": list(plan.gates),
                "reason": str(reason or "")[:200],
            },
            correlation_id=correlation_id(),
        )
    record_stage_event(
        settings,
        stage=plan.target,
        command="/rewind",
        result="ok",
        duration_ms=0.0,
        from_stage=plan.current,
        downgraded=len(downgraded),
        reason=str(reason or "")[:200] or None,
    )

    lines = [f"[specflow] 已回退 {plan.current} → {plan.target}（{plan.command} {plan.title}）"]
    if downgraded:
        lines.append(f"  产物降级 draft：{', '.join(downgraded)}（{len(downgraded)} 个）")
    if plan.gates:
        lines.append(f"  人门重置 pending：{', '.join(plan.gates)}")
    if plan.missing:
        lines.append(f"  尚未生成的产物：{', '.join(plan.missing)}")
    lines.append("  下一步：重跑该阶段命令，或 specflow status --check 确认一致。")
    return {
        "summary": "\n".join(lines),
        "plan": plan.to_dict(),
        "changed": True,
        "downgraded": downgraded,
        "gates": list(plan.gates),
    }
