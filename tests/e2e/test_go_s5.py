"""端到端：S5（/add）在 Go 栈上跑完两轮 TDD（A2 出口条件「Go fixture 走完 S5」）。

这条测试补的是 A2 遗留的「生成层待 live 模型」：
- 执行层（网关 + go test + 输出解析）此前已由 test_multi_stack_verifier 覆盖；
- 但**写入层**只认 Python 命名：`test_*.py` 之外的测试文件在 C-02 就被拦下，
  `*_test.go` 也拦得住 executor 的 C-03——S5 在 Go 仓库里根本走不动一步。

现在：测试文件按语言惯例放行，mock 数据集按栈分表（tdd-tests-go / tdd-impl-go），
于是整条链路可以确定性复现：测试先落盘 → 首轮 go test 失败 → failure_items 回流
→ 第二轮修复 → 3/3 全绿。

真跑 go 的用例在没有 go 的机器上 skip —— 不装环境就跳过，不写假通过。
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from specflow.agents.loop import TDDRunner
from specflow.agents.verifier import Verifier
from specflow.config import Settings
from specflow.llm import MockLLM

ROOT = Path(__file__).resolve().parents[2]
GO_S5_FIXTURE = ROOT / "fixtures" / "go-s5"
HAS_GO = shutil.which("go") is not None
# 宿主禁止删除临时目录时，go 清理 work dir 会把「已通过」改写成非 0 退出码；
# -work 保留不清理，退出码只反映测试本身（与单测里的约定一致）。
GO_EXTRA = ["-work"]

T1_TASK: dict[str, Any] = {
    "id": "T1",
    "title": "实现 ParsePlanDate",
    "desc": "把 YYYY-MM-DD 解析成 time.Time；空白与非 ISO 格式显式报错。",
    "files": ["plan_test.go", "plan_date.go"],
    "test_first": True,
    "estimate_h": 1.0,
    "acceptance": [
        "go test ./... 三条用例全绿",
        'ParsePlanDate("2026-11-01") 返回 2026-11-01',
        "空白字符串返回错误",
        "2026/11/01 这类非 ISO 格式返回错误",
    ],
}


def _go_cache_dirs(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """把 go 构建缓存/work dir 指到本次测试自己的目录（go 不会创建 GOTMPDIR）。"""
    cache = root / "gocache"
    tmp = root / "gotmp"
    cache.mkdir(parents=True, exist_ok=True)
    tmp.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("GOCACHE", str(cache))
    monkeypatch.setenv("GOTMPDIR", str(tmp))


def _settings(repo: Path) -> Any:
    return Settings.load(
        project_dir=repo,
        overrides={
            "LLM_MODE": "mock",
            "PLATFORM_MODE": "mock",
            "SPECFLOW_OWNER": "tester",
            "LLM_CACHE": "0",
        },
    )


def _read_events(settings) -> list[dict[str, Any]]:
    path = Path(settings.artifacts_dir) / "tdd-report.jsonl"
    assert path.exists(), "tdd-report.jsonl 未生成"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


@pytest.mark.skipif(not HAS_GO, reason="本机没有 go，跳过真实 S5-on-Go（不写假通过）")
def test_s5_runs_on_go_stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "go-repo"
    shutil.copytree(GO_S5_FIXTURE, repo)
    _go_cache_dirs(tmp_path, monkeypatch)

    settings = _settings(repo)
    settings.ensure_spec_dirs()
    runner = TDDRunner(
        settings,
        None,
        None,
        MockLLM(),
        None,
        verifier=Verifier(extra_args=GO_EXTRA),
    )

    outcome = runner.run_task(T1_TASK)

    # 两轮收敛：首轮 go test 失败 → 失败项回流 → 第二轮修复后全绿
    assert outcome.verdict == "pass", outcome.failure_items
    assert outcome.rounds == 2
    assert (outcome.passed, outcome.total) == (3, 3)
    assert outcome.failure_items == []

    # 测试先于实现：文件真实落盘，且首轮写的是故意有缺陷的实现
    assert (repo / "plan_test.go").is_file()
    assert (repo / "plan_date.go").is_file()
    pairs = [(event["role"], event["event"]) for event in outcome.events]
    assert pairs == [
        ("planner", "plan_ready"),
        ("test_writer", "test_written"),
        ("executor", "impl_written"),
        ("verifier", "fail"),
        ("planner", "plan_ready"),
        ("test_writer", "test_written"),
        ("executor", "impl_written"),
        ("verifier", "pass"),
    ]

    # 首轮失败项必须来自 go test 的真实输出（用例名可追溯），不是伪造的。
    # 布局串写成 "2006/01/02" 会同时打坏两条：合法 ISO 被拒、斜杠格式反被接受。
    fail_event = next(event for event in outcome.events if event["event"] == "fail")
    assert fail_event["failure_items"] == [
        "TestParsePlanDateOK",
        "TestParsePlanDateRejectsBadFormat",
    ]
    assert (fail_event["passed"], fail_event["total"]) == (1, 3)

    # 落盘的事件流可用于事后审计
    events = _read_events(settings)
    assert [event["event"] for event in events] == [
        "plan_ready",
        "test_written",
        "impl_written",
        "fail",
        "plan_ready",
        "test_written",
        "impl_written",
        "pass",
    ]


def test_go_test_files_pass_scope_but_impl_still_blocked(tmp_path: Path) -> None:
    """写入边界按语言惯例判定：`*_test.go` 归 test_writer，`*.go` 归 executor。

    这条不需要 go 工具链（纯规则判定），任何平台都能跑，防止规则回退到
    「只认 test_*.py」而把非 Python 栈重新锁死。
    """
    from specflow.agents.base import check_scope

    repo = tmp_path / "repo"
    repo.mkdir()
    task = {"id": "T1", "files": ["plan_test.go", "plan_date.go"]}

    assert check_scope("plan_test.go", task=task, role="test_writer", project_dir=repo).severity == "allow"
    denied = check_scope("plan_date.go", task=task, role="test_writer", project_dir=repo)
    assert denied.severity == "deny" and denied.rule_id == "C-02"

    assert check_scope("plan_date.go", task=task, role="executor", project_dir=repo).severity == "allow"
    blocked = check_scope("plan_test.go", task=task, role="executor", project_dir=repo)
    assert blocked.severity == "deny" and blocked.rule_id == "C-03"

    # Node 命名同样按惯例识别（不新增语言就自动覆盖，避免每条规则都要改）
    node_task = {"id": "T2", "files": ["store.test.ts", "store.ts"]}
    assert (
        check_scope("store.test.ts", task=node_task, role="test_writer", project_dir=repo).severity == "allow"
    )
    assert check_scope("store.ts", task=node_task, role="test_writer", project_dir=repo).rule_id == "C-02"


def test_agent_prompts_carry_stack_conventions(tmp_path: Path) -> None:
    """提示词必须带语言栈信息：写死 pytest 会让 live 模型在 Go 仓库产 Python 测试。

    这条不需要 go 工具链——只检查 messages 的构造结果，任何平台都能跑。
    """
    from specflow.agents.base import AgentContext, stack_payload
    from specflow.agents.executor import Executor
    from specflow.agents.test_writer import TestWriter

    repo = tmp_path / "go-repo"
    shutil.copytree(GO_S5_FIXTURE, repo)
    payload = stack_payload(repo)
    assert payload["name"] == "go"
    assert "_test.go" in payload["test_file"]
    assert payload["test_command"].startswith("go test")

    ctx = AgentContext(
        project_dir=repo,
        task=T1_TASK,
        tasks=[T1_TASK],
        design_brief="",
        domain_rules="",
        repo_brief="",
    )
    for agent in (TestWriter(MockLLM()), Executor(MockLLM())):
        messages = agent.build_messages(ctx)
        system = messages[0]["content"]
        user = messages[1]["content"]
        assert "stack" in system and "stack" in user
        assert '"name": "go"' in user
        assert "_test.go" in user
        assert "pytest" not in system
