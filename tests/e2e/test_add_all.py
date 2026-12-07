"""端到端：`/add --all` 一次跑完 tasks.md 里的所有任务，并把结果按任务汇总。

这条路径此前没有任何覆盖：`_run_add` 里 `args.get("all")` 分支写了，但演示与用例都只走
`--task T1`。多任务下的三处聚合逻辑（轮次取最大、通过数求和、失败项合并）全靠读代码——
真出问题时表现是「报告只写了第一个任务」这种安静的错误，不是崩。

夹具：把 mock 的 plan-task 数据扩成 4 个任务（同一组文件，避免写入范围把它们拦掉），
mock 的 tdd-* 数据不变——每个任务都复用同一套「先红后绿」的两轮剧本。
"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from specflow.artifacts.store import ArtifactStore
from specflow.cli import main


def _run(settings, argv: list[str], expect: int = 0) -> None:
    code = main(argv, settings=settings)
    assert code == expect, f"specflow {' '.join(argv)} 退出码 {code}（期望 {expect}）"


@pytest.fixture()
def four_task_plan(monkeypatch: pytest.MonkeyPatch):
    """把 mock 的 plan-task 从 1 个任务扩成 4 个（T1..T4，共用同一组文件）。"""
    from specflow.llm import mock_data

    responses = copy.deepcopy(mock_data.RESPONSES)
    plan = copy.deepcopy(mock_data._PLAN_TASK)
    base = plan["tasks"][0]
    for index in range(2, 5):
        task = copy.deepcopy(base)
        task["id"] = f"T{index}"
        task["title"] = f"{base['title']}（第 {index} 段）"
        plan["tasks"].append(task)
    plan["order"] = [task["id"] for task in plan["tasks"]]
    responses["plan-task"] = {"default": plan}
    monkeypatch.setattr(mock_data, "RESPONSES", responses)
    return plan


def test_add_all_runs_every_task_and_aggregates(settings, repo: Path, four_task_plan) -> None:
    _run(settings, ["init"])
    _run(settings, ["run", "/project-init"])
    _run(settings, ["run", "/domain-input"])
    _run(settings, ["run", "/prd-input", "docs/prd/visit-import.md"])
    _run(settings, ["run", "/explore"])
    _run(settings, ["run", "/tech-design"])
    _run(settings, ["gate", "approve", "design", "--as", "tester", "--note", "选型可接受"])
    _run(settings, ["run", "/plan-task"])

    store = ArtifactStore(settings)
    tasks = (store.load("tasks.md").appendix() or {})["tasks"]
    assert [task["id"] for task in tasks] == ["T1", "T2", "T3", "T4"]

    _run(settings, ["run", "/add", "--all"])

    report = store.load("tdd-report.md")
    appendix = report.appendix() or {}
    # 四个任务都真的跑了（不是只跑第一个）
    assert [task["task_id"] for task in appendix["tasks"]] == ["T1", "T2", "T3", "T4"]
    assert all(task["verdict"] == "pass" for task in appendix["tasks"])
    # 轮次取最大：四个任务各自两轮收敛 → 2，不是求和
    assert appendix["rounds"] == max(task["rounds"] for task in appendix["tasks"]) == 2
    # 通过数求和：7 × 4
    assert sum(task["passed"] for task in appendix["tasks"]) == 28
    assert sum(task["total"] for task in appendix["tasks"]) == 28
    assert appendix["verdict"] == "pass" and appendix["needs_human"] is False
    # 每个任务都留下实跑文件记录（S7 归档的事实来源）
    assert all(task["files"] for task in appendix["tasks"])
    # 报告正文的表格行数 = 任务数
    body = (settings.artifacts_dir / "tdd-report.md").read_text(encoding="utf-8")
    assert body.count("| T") >= 4


def test_add_all_isolates_a_failed_task(settings, repo: Path, four_task_plan, monkeypatch) -> None:
    """--all 下单个任务的执行异常不能打断整批：报告要落库，其余任务照跑。

    `run_task` 只把 GateBlocked 转成失败项；LLM 429 / 网络错误 / 非遵从模型的
    JSON 校验失败都会冒泡出循环。原实现因此「一个任务挂 → 后面任务不跑 →
    tdd-report.md 根本不落」，前面跑过的任务也白跑。这里让 T2 抛 LLMError，
    断言 T1/T3/T4 仍执行、报告含四个任务、T2 的失败项可读。
    """
    from specflow.agents.loop import TDDRunner
    from specflow.errors import LLMError

    _run(settings, ["init"])
    _run(settings, ["run", "/project-init"])
    _run(settings, ["run", "/domain-input"])
    _run(settings, ["run", "/prd-input", "docs/prd/visit-import.md"])
    _run(settings, ["run", "/explore"])
    _run(settings, ["run", "/tech-design"])
    _run(settings, ["gate", "approve", "design", "--as", "tester", "--note", "选型可接受"])
    _run(settings, ["run", "/plan-task"])

    real_run_task = TDDRunner.run_task
    attempted: list[str] = []

    def flaky(self, task, **kwargs):
        attempted.append(task["id"])
        if task["id"] == "T2":
            raise LLMError("DashScope 429: 使用量超出频率限制")
        return real_run_task(self, task, **kwargs)

    monkeypatch.setattr(TDDRunner, "run_task", flaky)

    # 有任务需要人工介入 → 有界退出 3，而不是未预期错误 1
    _run(settings, ["run", "/add", "--all"], expect=3)

    assert attempted == ["T1", "T2", "T3", "T4"]

    store = ArtifactStore(settings)
    appendix = store.load("tdd-report.md").appendix() or {}
    assert [task["task_id"] for task in appendix["tasks"]] == ["T1", "T2", "T3", "T4"]
    by_id = {task["task_id"]: task for task in appendix["tasks"]}
    assert by_id["T2"]["verdict"] == "needs_human"
    assert any("429" in item["error"] for item in by_id["T2"]["failures"])
    assert all(by_id[task_id]["verdict"] == "pass" for task_id in ("T1", "T3", "T4"))
    assert appendix["verdict"] == "needs_human" and appendix["needs_human"] is True


def test_add_all_rejects_when_task_list_is_empty(settings, repo: Path, capsys) -> None:
    """没有 tasks.md 时不给「--all 跑个寂寞」，明确报缺上游产物。

    门控在进 S5 之前就拦住（exit 2），而不是跑到 `args.get("all")` 才发现没东西可跑。
    """
    _run(settings, ["init"])
    _run(settings, ["run", "/add", "--all"], expect=2)
    captured = capsys.readouterr()
    assert "tasks.md" in captured.err and "缺少上游产物" in captured.err
