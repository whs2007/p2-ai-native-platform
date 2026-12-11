"""`.spec/state.json`：阶段状态机（docs/07 §3.1 / §5.3）。

字段与 07 §3.1 完全一致；所有写入走 `util.dump_json`（tmp + os.replace 原子替换）。
`StateStore` 的变更类方法会顺手落盘（hooks 里直接调用后不再单独 save 也能持久化）。
"""

from __future__ import annotations

import json
import os
import random
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from specflow.engine.backend import FileBackend, StateBackend, StateSnapshot
from specflow.errors import IllegalTransition, SchemaVersionError, StateConflict
from specflow.migrations import CURRENT_SCHEMA
from specflow.observability import log_event
from specflow.util import now_iso

#: 阶段顺序（S0A < S0B < S1 < ... < S7），用于 `advance` 的「只进不退」语义
STAGE_ORDER: tuple[str, ...] = ("S0A", "S0B", "S1", "S2", "S3", "S4", "S5", "S6", "S7")
_STAGE_INDEX: dict[str, int] = {stage: index for index, stage in enumerate(STAGE_ORDER)}

GATE_STATUSES: tuple[str, ...] = ("pending", "approved", "rejected", "superseded")


@dataclass
class GateState:
    """人门状态：`gates.<name>`（design / agents-md / tdd / qa ...）。"""

    status: str = "pending"
    by: str | None = None
    note: str | None = None
    at: str | None = None
    round: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "by": self.by,
            "note": self.note,
            "at": self.at,
            "round": self.round,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> GateState:
        data = dict(data or {})
        try:
            round_no = int(data.get("round") or 0)
        except (TypeError, ValueError):
            round_no = 0
        return cls(
            status=str(data.get("status") or "pending"),
            by=data.get("by"),
            note=data.get("note"),
            at=data.get("at"),
            round=round_no,
        )


@dataclass
class State:
    """阶段 / 产物 / 门控 / 轮次的持久化状态。"""

    schema_version: int = CURRENT_SCHEMA
    #: 写入代数（CAS 比较值）。每成功写一次 +1；load 时从盘上读出，
    #: save 时作为 `expected` 提交，盘上不是这一版就说明被别人改过。
    revision: int = 0
    stage: str = "S0A"
    owner: str = "specflow-user"
    artifacts: dict[str, dict] = field(default_factory=dict)
    gates: dict[str, GateState] = field(default_factory=dict)
    rounds: dict[str, int] = field(default_factory=dict)
    gate_failures: dict[str, int] = field(default_factory=dict)
    needs_human: bool = False
    last_command: str = ""
    updated_at: str = ""

    # ------------------------------------------------------------------ #
    # 序列化
    # ------------------------------------------------------------------ #
    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": int(self.schema_version),
            "revision": int(self.revision),
            "stage": self.stage,
            "owner": self.owner,
            "artifacts": {name: dict(info or {}) for name, info in (self.artifacts or {}).items()},
            "gates": {name: gate.to_dict() for name, gate in (self.gates or {}).items()},
            "rounds": {name: int(value) for name, value in (self.rounds or {}).items()},
            "gate_failures": {name: int(value) for name, value in (self.gate_failures or {}).items()},
            "needs_human": bool(self.needs_human),
            "last_command": self.last_command,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> State:
        data = dict(data or {})
        raw_gates = data.get("gates")
        gates_raw: Mapping[str, Any] = raw_gates if isinstance(raw_gates, Mapping) else {}
        if gates_raw and all(isinstance(value, GateState) for value in gates_raw.values()):
            gates = {str(name): value for name, value in gates_raw.items()}
        else:
            gates = {str(name): GateState.from_dict(value) for name, value in gates_raw.items()}
        raw_artifacts = data.get("artifacts")
        artifacts_raw: Mapping[str, Any] = raw_artifacts if isinstance(raw_artifacts, Mapping) else {}
        artifacts = {
            str(name): dict(info or {}) for name, info in artifacts_raw.items() if isinstance(info, Mapping)
        }
        rounds = _int_map(data.get("rounds"))
        gate_failures = _int_map(data.get("gate_failures"))
        stage = str(data.get("stage") or "S0A")
        if stage not in _STAGE_INDEX:
            stage = "S0A"
        try:
            schema_version = int(data.get("schema_version") or 1)
        except (TypeError, ValueError):
            schema_version = 1
        # 版本护栏（生产就绪批次 A）：数据比程序新时必须停，而不是"尽力读"。
        if schema_version > CURRENT_SCHEMA:
            raise SchemaVersionError(
                f".spec/state.json 的数据版本是 v{schema_version}，本程序只支持到 v{CURRENT_SCHEMA}。",
                hint=(
                    "升级 specflow 到匹配版本后再操作；或用 `specflow migrate --check` 查看版本详情。"
                    "用当前版本继续读写会静默丢弃新字段，造成不可逆的数据损失。"
                ),
            )
        return cls(
            schema_version=schema_version,
            revision=_revision_of(data),
            stage=stage,
            owner=str(data.get("owner") or "specflow-user"),
            artifacts=artifacts,
            gates=gates,
            rounds=rounds,
            gate_failures=gate_failures,
            needs_human=bool(data.get("needs_human") or False),
            last_command=str(data.get("last_command") or ""),
            updated_at=str(data.get("updated_at") or ""),
        )

    # ------------------------------------------------------------------ #
    # 只读查询
    # ------------------------------------------------------------------ #
    def artifact_hash(self, name: str) -> str | None:
        info = (self.artifacts or {}).get(name) or {}
        value = info.get("hash")
        return str(value) if value else None

    def artifact_status(self, name: str) -> str | None:
        info = (self.artifacts or {}).get(name) or {}
        value = info.get("status")
        return str(value) if value else None

    # ------------------------------------------------------------------ #
    # 变更（返回 self，便于链式调用；updated_at 自动刷新）
    # ------------------------------------------------------------------ #
    def advance(self, stage_id: str) -> State:
        """`stage = max(当前, stage_id)`：只进不退。"""
        if stage_id not in _STAGE_INDEX:
            raise IllegalTransition(f"未知阶段：{stage_id!r}（可选：{'/'.join(STAGE_ORDER)}）")
        if _STAGE_INDEX[stage_id] > _STAGE_INDEX.get(self.stage, 0):
            self.stage = stage_id
        self.updated_at = now_iso()
        return self

    def record_artifact(
        self,
        name: str,
        version: int,
        hash: str,
        status: str,
        stage: str | None = None,
        *,
        approved_by: str | None = None,
    ) -> State:
        """登记产物；`approved_by` 区分人工审批与 `verifier:auto` 机器自批。"""
        previous = dict((self.artifacts or {}).get(name) or {})
        info: dict[str, Any] = {
            "version": int(version),
            "hash": str(hash),
            "status": str(status),
            "stage": str(stage or self.stage),
            "updated_at": now_iso(),
        }
        if approved_by is not None:
            info["approved_by"] = str(approved_by)
        elif "approved_by" in previous:
            info["approved_by"] = previous["approved_by"]
        self.artifacts[name] = info
        self.updated_at = now_iso()
        return self

    def approval_by(self, name: str) -> str:
        """返回产物审批主体；空串表示未标注（严格门控视为未人工批准）。"""
        return str(((self.artifacts or {}).get(name) or {}).get("approved_by") or "")

    def record_gate(
        self,
        name: str,
        status: str,
        *,
        by: str | None = None,
        note: str | None = None,
    ) -> State:
        if status not in GATE_STATUSES:
            raise IllegalTransition(f"非法的人门状态：{status!r}（可选：{'/'.join(GATE_STATUSES)}）")
        previous = (self.gates or {}).get(name)
        round_no = previous.round if isinstance(previous, GateState) else 0
        # 打回后重新批准 → 审批轮次 +1（07 §3.1 的 gate.round 语义）
        if previous is not None and previous.status == "rejected" and status == "approved":
            round_no += 1
        self.gates[name] = GateState(
            status=status,
            by=by or (previous.by if previous is not None else None),
            note=note if note is not None else (previous.note if previous is not None else None),
            at=now_iso(),
            round=round_no,
        )
        self.updated_at = now_iso()
        return self

    def bump_round(self, stage_id: str) -> int:
        if stage_id not in _STAGE_INDEX:
            raise IllegalTransition(f"未知阶段：{stage_id!r}")
        current = int((self.rounds or {}).get(stage_id) or 0) + 1
        self.rounds[stage_id] = current
        self.updated_at = now_iso()
        return current

    def record_gate_failure(self, slug: str) -> int:
        current = int((self.gate_failures or {}).get(slug) or 0) + 1
        self.gate_failures[slug] = current
        self.updated_at = now_iso()
        return current

    def clear_gate_failures(self, slug: str) -> None:
        if self.gate_failures and slug in self.gate_failures:
            self.gate_failures.pop(slug, None)
        self.updated_at = now_iso()

    def set_needs_human(self, flag: bool) -> State:
        self.needs_human = bool(flag)
        self.updated_at = now_iso()
        return self


def _int_map(raw: Any) -> dict[str, int]:
    if not isinstance(raw, Mapping):
        return {}
    result: dict[str, int] = {}
    for key, value in raw.items():
        try:
            result[str(key)] = int(value)
        except (TypeError, ValueError):
            continue
    return result


def _revision_of(data: Mapping[str, Any]) -> int:
    """取写入代数；缺失/非法一律 0（v2 及更早的数据没有这个字段）。"""
    try:
        return max(0, int(data.get("revision") or 0))
    except (TypeError, ValueError):
        return 0


class StateStore:
    """`.spec/state.json` 的读写入口（跨进程 CAS 写）。

    写入语义从「原子替换」升级为「原子替换 + 写入代数校验」（批次 E）：
    `save()` 带上 load 时读到的 `revision`，盘的版本已变则抛 `StateConflict`
    而不是覆盖。详见 `specflow/engine/backend.py` 的模块文档。
    """

    def __init__(self, path: Path, *, backend: StateBackend | None = None) -> None:
        self.path = Path(path)
        #: 存储后端。默认文件实现；换 SQL/对象存储只替换这里，上层调用点不动。
        self.backend: StateBackend = backend or FileBackend(self.path)
        self._state: State | None = None
        #: 上一次 `load()` 若发现损坏并隔离，这里记录隔离文件路径（供 doctor/演练断言）
        self.last_recovery: Path | None = None

    # ------------------------------------------------------------------ #
    # 读写
    # ------------------------------------------------------------------ #
    def load(self) -> State:
        try:
            snapshot = self.backend.read()
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
            # 只隔离"内容坏了"。OSError（路径成目录、权限、盘掉线）不在这里兜：
            # 那不是数据损坏，静默给一个空状态会让人以为进度丢了并重建。
            self.last_recovery = self._quarantine(f"读取失败：{exc}")
            snapshot = StateSnapshot({}, 0, False)

        if not snapshot.exists:
            state = State(owner="specflow-user", updated_at=now_iso())
            try:
                state.revision = self.backend.write(state.to_dict(), 0)
            except StateConflict:
                # 「首次创建」是幂等的：别的进程先建好了，用它的结果即可，
                # 不该因为"两个人同时 init"就报冲突。
                snapshot = self.backend.read()
                state = State.from_dict(snapshot.payload)
        else:
            state = State.from_dict(snapshot.payload)
        self._state = state
        return state

    # ------------------------------------------------------------------ #
    # 损坏隔离：宁可留下现场，也不能把进度静默清零
    # ------------------------------------------------------------------ #
    def _quarantine(self, reason: str) -> Path:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        target = self.path.with_name(f"{self.path.name}.corrupt-{stamp}")
        suffix = 0
        while target.exists():
            suffix += 1
            target = self.path.with_name(f"{self.path.name}.corrupt-{stamp}-{suffix}")
        try:
            os.replace(self.path, target)
        except OSError:
            target = self.path
        message = (
            f"state.json 已损坏并被隔离（{reason}）。原文件：{target}；"
            "本次从空白状态启动，进度需人工从 .spec/backup/ 或隔离文件恢复。"
        )
        print(f"[warn] {message}", file=sys.stderr)
        log_event("state.corrupt", level="warning", reason=reason, quarantined=str(target))
        return target

    def save(self, state: State, *, force: bool = False) -> None:
        """落盘。`force=True` 跳过版本校验（仅 `init --force` 这类重建场景用）。"""
        if not isinstance(state, State):
            raise IllegalTransition("StateStore.save 只接受 State 实例")
        if state.updated_at == "":
            state.updated_at = now_iso()
        state.revision = self.backend.write(state.to_dict(), state.revision, force=force)
        self._state = state

    @property
    def state(self) -> State:
        if self._state is None:
            return self.load()
        return self._state

    # ------------------------------------------------------------------ #
    # 便捷变更（自动落盘）
    # ------------------------------------------------------------------ #
    def advance(self, stage_id: str) -> State:
        return self._mutate(lambda state: state.advance(stage_id))

    def record_artifact(
        self,
        name: str,
        version: int,
        hash: str,
        status: str,
        stage: str | None = None,
        *,
        approved_by: str | None = None,
    ) -> State:
        return self._mutate(
            lambda state: state.record_artifact(name, version, hash, status, stage, approved_by=approved_by)
        )

    def record_gate(
        self,
        name: str,
        status: str,
        *,
        by: str | None = None,
        note: str | None = None,
    ) -> State:
        return self._mutate(lambda state: state.record_gate(name, status, by=by, note=note))

    def bump_round(self, stage_id: str) -> int:
        state = self._mutate(lambda current: current.bump_round(stage_id))
        return int((state.rounds or {}).get(stage_id) or 0)

    def record_gate_failure(self, slug: str) -> int:
        box: dict[str, int] = {}

        def apply(state: State) -> None:
            box["count"] = state.record_gate_failure(slug)

        self._mutate(apply)
        return int(box.get("count") or 0)

    def clear_gate_failures(self, slug: str) -> None:
        self._mutate(lambda state: state.clear_gate_failures(slug))

    def set_needs_human(self, flag: bool) -> State:
        return self._mutate(lambda state: state.set_needs_human(flag))

    #: 冲突重试次数。**这个数不是拍脑袋定的**：先取 3（≈4 次尝试）跑 4 进程 × 5 次写，
    #: 实测有 worker 把 4 次机会全撞掉、直接抛 `StateConflict` 崩掉（见留痕批次 12）——
    #: 说明"毫秒级事务撞不上几次"的直觉是错的：状态写是整文件重写，N 个写者两两冲突。
    #: 8 次（≈9 次尝试）在 4 进程压测下稳定收敛，最坏退避上限 ~0.7s，仍远短于一次人工重跑。
    CONFLICT_RETRIES = 8
    #: 首次退避基数（秒）；指数增长 + 随机抖动，避免两个写者同步重撞。
    CONFLICT_BACKOFF_S = 0.005
    #: 单次退避上限（秒）：不让第 N 次退避长到"用户以为卡住了"。
    CONFLICT_BACKOFF_MAX_S = 0.2

    def _mutate(self, callback, *, retries: int | None = None) -> State:
        """读-改-写，冲突时**在存储层收敛**（有界重试 + 退避），不把冲突甩给调用方。

        为什么必须在这里重试：

        - CLI 冲突后「重跑一次」是**人**的动作，报错退出没问题；
        - hook 是**自动写者**，没有人会替它重跑。没有重试时，「冲突被检出」在业务上
          等价于「这次计数真的丢了」——检测得越准，丢得越准；
        - 更糟的是 hook 的兜底路径会绕开 CAS 直接写盘，等于自己在冲突时刻把保护关掉。

        重试的代价是可能把「别人改了一半」读到内存，所以每次重试都**重新 load**，
        回调在新对象上重放（回调只依赖入参，重放安全）。超过次数上限仍抛
        `StateConflict`：说明不是短时竞争，而是有人长时间占着状态，该让人来看。
        """
        attempts = self.CONFLICT_RETRIES if retries is None else max(0, int(retries))
        state = self.load()
        for attempt in range(attempts + 1):
            callback(state)
            try:
                self.save(state)
                return state
            except StateConflict:
                if attempt >= attempts:
                    raise
                delay = min(self.CONFLICT_BACKOFF_MAX_S, self.CONFLICT_BACKOFF_S * (2**attempt))
                time.sleep(delay + random.uniform(0, delay))
                state = self.load()
        raise IllegalTransition("状态写入重试逻辑异常：循环未返回也未抛出")
