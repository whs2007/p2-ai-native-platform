"""端到端：S5（/add）在 Node 栈上跑完两轮 TDD。

与 test_go_s5 同一条验收思路，补的是第三栈：
- 写入边界按语言惯例放行 `*.test.mjs`（C-02），executor 不得改它（C-03）；
- `npm test` 走 `node --test --test-reporter=tap`，失败项用例名从 TAP 的
  `not ok N - <name>` 里取——不是一句「退出码 1」；
- 首轮两个 bug（空白串不报错 + 斜杠容错）→ 2 条失败回流 → 第二轮 3/3 全绿。

边界：Windows 上 `npm` 是 `npm.cmd`，`subprocess` 不经过 shell 无法直接 spawn
（CreateProcess 找不到可执行文件），本用例在 Windows skip —— 这是执行网关已知的
平台边界，不是测试放水。POSIX（Linux/macOS/CI ubuntu）上真跑。
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from specflow.agents.loop import TDDRunner
from specflow.config import Settings
from specflow.llm import MockLLM

ROOT = Path(__file__).resolve().parents[2]
NODE_S5_FIXTURE = ROOT / "fixtures" / "node-s5"
HAS_NPM = shutil.which("npm") is not None
# npm.cmd 在 Windows 上必须经 cmd.exe 才能启动，网关坚持 shell=False（防注入）。
# 这里如实 skip 并在 ADR-028 记录，而不是为了绿灯给网关开一个 shell 口子。
SKIP_REASON = "Windows 下 npm.cmd 需 shell，网关不提供 shell 通道（见 ADR-028）"

T1_TASK: dict[str, Any] = {
    "id": "T1",
    "title": "实现 parsePlanDate",
    "desc": "把 YYYY-MM-DD 解析成 UTC 零点的 Date；空白与非 ISO 格式抛错。",
    "files": ["plan.test.mjs", "plan_date.mjs"],
    "test_first": True,
    "estimate_h": 1.0,
    "acceptance": [
        "npm test 三条用例全绿",
        'parsePlanDate("2026-11-01") 的 ISO 日期为 2026-11-01',
        "空白字符串抛错",
        "2026/11/01 这类非 ISO 格式抛错",
    ],
}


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


@pytest.mark.skipif(not HAS_NPM, reason="本机没有 npm，跳过真实 S5-on-Node（不写假通过）")
@pytest.mark.skipif(os.name == "nt", reason=SKIP_REASON)
def test_s5_runs_on_node_stack(tmp_path: Path) -> None:
    repo = tmp_path / "node-repo"
    shutil.copytree(NODE_S5_FIXTURE, repo)

    settings = _settings(repo)
    settings.ensure_spec_dirs()
    runner = TDDRunner(settings, None, None, MockLLM(), None)

    outcome = runner.run_task(T1_TASK)

    assert outcome.verdict == "pass", outcome.failure_items
    assert outcome.rounds == 2
    assert (outcome.passed, outcome.total) == (3, 3)
    assert outcome.failure_items == []

    assert (repo / "plan.test.mjs").is_file()
    assert (repo / "plan_date.mjs").is_file()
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

    # 失败项必须带 TAP 用例名。两个 bug 与时区无关（UTC / UTC+8 失败集一致）：
    # 空白串返回纪元零点、斜杠被“顺手容错”。
    fail_event = next(event for event in outcome.events if event["event"] == "fail")
    assert fail_event["failure_items"] == ["拒绝空白字符串", "拒绝非 ISO 格式"]
    assert (fail_event["passed"], fail_event["total"]) == (1, 3)

    report = Path(settings.artifacts_dir) / "tdd-report.jsonl"
    events = [json.loads(line) for line in report.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [event["event"] for event in events].count("fail") == 1


def test_tap_failure_names_are_extracted() -> None:
    """解析器级：`not ok` 用例名进 failure_items；没有名字才退回通用标签。"""
    from specflow.agents.verifier import parse_generic_output

    tap = (
        "TAP version 13\n"
        "not ok 1 - 解析合法 ISO 日期\n"
        "ok 2 - 拒绝空白字符串\n"
        "not ok 3 - 拒绝非 ISO 格式\n"
        "# tests 3\n# pass 1\n# fail 2\n"
    )
    result = parse_generic_output(tap, 1)
    assert [item["case"] for item in result["failure_items"]] == ["解析合法 ISO 日期", "拒绝非 ISO 格式"]
    assert (result["passed_count"], result["total"]) == (1, 3)

    generic = parse_generic_output("boom\nsegfault\n", 1)
    assert [item["case"] for item in generic["failure_items"]] == ["<test>"]


def test_tap_parser_tolerates_indent_and_file_level_lines() -> None:
    """CI 真红过一次：只认行首的 `not ok` 会在某些 node 版本上丢掉用例名。

    三种形态必须都能拿到用例名：缩进（文件当 subtest 包裹）、
    文件级汇总行混在中间、同名重复行。文件级行只在没有用例名时才当兜底。
    """
    from specflow.agents.verifier import parse_generic_output

    indented = (
        "TAP version 13\n"
        "# Subtest: plan.test.mjs\n"
        "    not ok 1 - 解析合法 ISO 日期\n"
        "    not ok 2 - 拒绝非 ISO 格式\n"
        "    # fail 2\n"
    )
    assert [i["case"] for i in parse_generic_output(indented, 1)["failure_items"]] == [
        "解析合法 ISO 日期",
        "拒绝非 ISO 格式",
    ]

    mixed = "not ok 1 - 拒绝空白字符串\nnot ok 2 - 拒绝非 ISO 格式\nnot ok 1 - plan.test.mjs\n"
    assert [i["case"] for i in parse_generic_output(mixed, 1)["failure_items"]] == [
        "拒绝空白字符串",
        "拒绝非 ISO 格式",
    ]

    file_only = "not ok 1 - plan.test.mjs\n"
    assert [i["case"] for i in parse_generic_output(file_only, 1)["failure_items"]] == ["plan.test.mjs"]

    duplicated = "not ok 1 - 同一条\nnot ok 1 - 同一条\n"
    assert [i["case"] for i in parse_generic_output(duplicated, 1)["failure_items"]] == ["同一条"]
