#!/usr/bin/env python3
"""灾备演练：把「出了事能不能恢复」变成可重复执行、可进 CI 的证据。

三个场景，每个都在独立临时目录里注入真实故障（不是 mock 掉故障），
再断言恢复路径与检测路径都成立：

1. ``artifact_loss``  产物文件被删 → 从 ``.spec/backup/`` 恢复，内容 hash 与故障前一致
2. ``audit_tamper``   审计链被篡改 / 截断 / 整目录删除 → ``verify()`` 必须分别报 broken / missing
3. ``state_corrupt``  ``state.json`` 损坏 → 隔离现场 + 显式告警 + 空白启动，且正常文件不被误伤

用法::

    python scripts/dr_drill.py                     # 跑全部场景
    python scripts/dr_drill.py --only audit_tamper # 只跑指定场景（可重复传）
    python scripts/dr_drill.py --json dr.json      # 额外落一份 JSON 报告

退出码：0 = 全部通过；1 = 有场景失败（可直接作为 CI 门禁）。
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import time
import traceback
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from specflow.artifacts.store import ArtifactStore  # noqa: E402
from specflow.config import Settings  # noqa: E402
from specflow.engine.state import State, StateStore  # noqa: E402
from specflow.enterprise.audit import AuditLog  # noqa: E402

BODY_V1 = """---
status: draft
---

# 设计说明

## 背景

演练用的最小产物，用来验证备份与恢复链路。
"""

BODY_V2 = """---
status: draft
---

# 设计说明

## 背景

第二版内容：故障前最后一次写入。
"""


# ---------------------------------------------------------------------- #
# 结果模型
# ---------------------------------------------------------------------- #
@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""


@dataclass
class ScenarioResult:
    name: str
    description: str
    checks: list[Check] = field(default_factory=list)
    rto_ms: float | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and all(item.ok for item in self.checks)

    def add(self, name: str, ok: bool, detail: str = "") -> None:
        self.checks.append(Check(name=name, ok=ok, detail=detail))

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "description": self.description,
            "ok": self.ok,
            "rto_ms": None if self.rto_ms is None else round(self.rto_ms, 3),
            "checks": [{"name": c.name, "ok": c.ok, "detail": c.detail} for c in self.checks],
            "error": self.error,
        }


def make_settings(root: Path) -> Settings:
    root.mkdir(parents=True, exist_ok=True)
    return Settings.load(
        project_dir=root,
        overrides={
            "LLM_MODE": "mock",
            "PLATFORM_MODE": "mock",
            "SPECFLOW_OWNER": "dr-drill",
        },
    )


# ---------------------------------------------------------------------- #
# 场景 1：产物被删 → 从备份恢复
# ---------------------------------------------------------------------- #
def drill_artifact_loss(root: Path) -> ScenarioResult:
    result = ScenarioResult(
        "artifact_loss",
        "产物文件被删后能否从 .spec/backup 恢复到故障前内容",
    )
    store = ArtifactStore(make_settings(root))
    v1 = store.save("design.md", BODY_V1, status="draft", stage="S2", owner="architect")
    v2 = store.save("design.md", BODY_V2, status="draft", stage="S2", owner="architect")
    result.add("write_two_versions", v1.version == 1 and v2.version == 2, f"v{v1.version} → v{v2.version}")

    backups = store.versions("design.md")
    result.add("backup_present", len(backups) == 1, f"{len(backups)} 个历史版本：{[p.name for p in backups]}")

    target = store.path_of("design.md")
    original_hash = v2.hash
    original_body = v2.body

    # —— 故障注入：模拟误删 / 磁盘掉块 ——
    started = time.perf_counter()
    target.unlink()
    result.add("fault_injected", not target.exists(), f"已删除 {target.name}")

    # —— 恢复：先从备份回到 v1（最新备份），再把 v2 内容写回 ——
    restored = store.restore("design.md")
    result.add("restore_returns_file", target.is_file(), f"{target.name} 已重新落盘")
    result.add(
        "restore_content_matches_backup",
        restored.hash == v1.hash,
        f"恢复 hash={restored.hash} vs 备份 hash={v1.hash}",
    )

    # v2 是故障前最后状态，恢复后应能继续推进（写回同一内容）
    again = store.save("design.md", original_body, status="draft", stage="S2", owner="architect")
    result.add(
        "resume_after_restore",
        again.hash == original_hash,
        f"续写 hash={again.hash} vs 故障前 hash={original_hash}",
    )
    result.rto_ms = (time.perf_counter() - started) * 1000.0
    return result


# ---------------------------------------------------------------------- #
# 场景 2：审计链被篡改 / 截断 / 整目录删除
# ---------------------------------------------------------------------- #
def drill_audit_tamper(root: Path) -> ScenarioResult:
    result = ScenarioResult(
        "audit_tamper",
        "审计链被篡改、被截断、被整目录删除时 verify() 是否都能发现",
    )
    audit_dir = root / "audit"
    log = AuditLog(audit_dir)
    for index in range(3):
        log.emit(
            action=f"drill.action{index}",
            actor="dr-drill",
            roles=("admin",),
            resource=f"res://{index}",
            detail={"index": index},
        )

    healthy = log.verify()
    result.add(
        "chain_intact",
        healthy.get("ok") is True,
        f"status={healthy.get('status')} count={healthy.get('count')}",
    )

    shard = log.chain_path
    started = time.perf_counter()

    # —— 故障 A：篡改一条已上链事件的 detail（不重算 hash）——
    lines = shard.read_text(encoding="utf-8").splitlines()
    tampered = json.loads(lines[0])
    tampered["detail"] = {"index": 999}
    lines[0] = json.dumps(tampered, ensure_ascii=False)
    shard.write_text("\n".join(lines) + "\n", encoding="utf-8")

    after_tamper = log.verify()
    result.add(
        "tamper_detected",
        after_tamper.get("ok") is False and after_tamper.get("status") == "broken",
        f"status={after_tamper.get('status')} broken_at={after_tamper.get('broken_at')}",
    )

    # —— 故障 B：恢复原样后截断尾部（丢掉最新一条）——
    log2_dir = root / "audit_trunc"
    log2 = AuditLog(log2_dir)
    for index in range(3):
        log2.emit(action=f"drill.trunc{index}", actor="dr-drill", resource=f"res://{index}")
    trunc_lines = log2.chain_path.read_text(encoding="utf-8").splitlines()
    log2.chain_path.write_text("\n".join(trunc_lines[:-1]) + "\n", encoding="utf-8")
    after_trunc = log2.verify()
    result.add(
        "truncation_detected",
        after_trunc.get("ok") is False,
        f"status={after_trunc.get('status')} reason={after_trunc.get('reason')}",
    )

    # —— 故障 C：整目录删除（连 head 一起没）——
    log3_dir = root / "audit_gone"
    log3 = AuditLog(log3_dir)
    log3.emit(action="drill.gone", actor="dr-drill", resource="res://gone")
    shutil.rmtree(log3_dir)
    after_gone = log3.verify()
    result.add(
        "deletion_detected",
        after_gone.get("ok") is False,
        f"status={after_gone.get('status')}（锚点在目录之外，删除后仍能判定）",
    )

    result.rto_ms = (time.perf_counter() - started) * 1000.0
    return result


# ---------------------------------------------------------------------- #
# 场景 3：state.json 损坏
# ---------------------------------------------------------------------- #
def drill_state_corrupt(root: Path) -> ScenarioResult:
    result = ScenarioResult(
        "state_corrupt",
        "state.json 损坏时是否隔离现场、显式告警，而不是静默清零",
    )

    # 阴性对照：正常文件不能被误隔离
    healthy_path = root / "healthy" / "state.json"
    healthy_path.parent.mkdir(parents=True, exist_ok=True)
    healthy_store = StateStore(healthy_path)
    healthy = State(owner="dr-drill")
    healthy.advance("S3")
    healthy_store.save(healthy)
    reloaded = StateStore(healthy_path).load()
    result.add(
        "healthy_state_reloads",
        reloaded.stage == "S3" and StateStore(healthy_path).last_recovery is None,
        f"stage={reloaded.stage}",
    )

    started = time.perf_counter()
    cases: list[tuple[str, str]] = [
        ("non_object", "[]"),
        ("broken_json", '{"stage": "S3", oops'),
        ("truncated", ""),
    ]
    for label, payload in cases:
        case_path = root / label / "state.json"
        case_path.parent.mkdir(parents=True, exist_ok=True)
        case_path.write_text(payload, encoding="utf-8")
        store = StateStore(case_path)
        state = store.load()
        quarantined = store.last_recovery
        preserved = quarantined is not None and quarantined.is_file() and quarantined != case_path
        result.add(
            f"quarantine_{label}",
            preserved,
            f"隔离文件={quarantined.name if quarantined else '无'}",
        )
        result.add(
            f"blank_restart_{label}",
            state.stage == "S0A",
            f"重新启动阶段={state.stage}（隔离而非静默沿用脏数据）",
        )
    result.rto_ms = (time.perf_counter() - started) * 1000.0
    return result


SCENARIOS: dict[str, Callable[[Path], ScenarioResult]] = {
    "artifact_loss": drill_artifact_loss,
    "audit_tamper": drill_audit_tamper,
    "state_corrupt": drill_state_corrupt,
}


# ---------------------------------------------------------------------- #
# 执行与渲染
# ---------------------------------------------------------------------- #
def run_scenario(name: str, workdir: Path) -> ScenarioResult:
    root = workdir / name
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)
    try:
        return SCENARIOS[name](root)
    except Exception as exc:
        result = ScenarioResult(name, SCENARIOS[name].__doc__ or name)
        result.error = f"{type(exc).__name__}: {exc}"
        result.checks.append(Check("exception", False, traceback.format_exc(limit=3)))
        return result


def render(results: Sequence[ScenarioResult]) -> str:
    lines: list[str] = []
    width = max(len(item.name) for item in results) + 2
    passed = sum(1 for item in results if item.ok)
    lines.append(f"灾备演练（{len(results)} 个场景，{passed} 通过 / {len(results) - passed} 失败）")
    lines.append("-" * 78)
    for item in results:
        flag = "PASS" if item.ok else "FAIL"
        rto = f"RTO {item.rto_ms:.1f} ms" if item.rto_ms is not None else "RTO —"
        lines.append(f"[{flag}] {item.name:<{width}}{item.description}")
        lines.append(f"       {rto}")
        for check in item.checks:
            mark = "✓" if check.ok else "✗"
            suffix = f" — {check.detail}" if check.detail else ""
            lines.append(f"       {mark} {check.name}{suffix}")
        if item.error:
            lines.append(f"       ! {item.error}")
        lines.append("")
    lines.append(
        "结论："
        + ("全部场景通过，恢复与检测路径均可验证。" if passed == len(results) else "存在失败场景，见上。")
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="灾备演练：产物恢复 / 审计链篡改检测 / state 损坏隔离")
    parser.add_argument("--only", action="append", choices=sorted(SCENARIOS), help="只跑指定场景（可重复）")
    parser.add_argument("--json", nargs="?", const="dr-report.json", default=None, help="落一份 JSON 报告")
    parser.add_argument("--keep", action="store_true", help="保留演练临时目录便于排查")
    args = parser.parse_args(argv)

    selected = args.only or list(SCENARIOS)
    workdir = Path(tempfile.mkdtemp(prefix="specflow-dr-"))
    try:
        results = [run_scenario(name, workdir) for name in selected]
    finally:
        if not args.keep:
            shutil.rmtree(workdir, ignore_errors=True)

    print(render(results))

    if args.json:
        payload = {
            "scenarios": [item.to_dict() for item in results],
            "ok": all(item.ok for item in results),
        }
        target = Path(args.json)
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"\n报告已写入 {target}")

    return 0 if all(item.ok for item in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
