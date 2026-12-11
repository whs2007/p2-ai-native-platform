"""E4 eval harness 单测：基线分类 / 注入对照 / 两轮回流 / 漂移检测 / 元数据。

v2 新增：TDD 用例真跑两轮对比、baseline drift、可复现元数据、strict 退出码。
"""

from __future__ import annotations

import copy
from pathlib import Path

from scripts import agent_eval
from scripts.agent_eval import (
    GOLDEN_CASES,
    compare_baseline,
    evaluate,
    main,
    run_case,
    run_tdd_flow,
)


def test_golden_cases_pass_baseline() -> None:
    for case in GOLDEN_CASES:
        ok, failures = run_case(case)
        assert ok, f"{case.id}: {failures}"


def test_evaluate_k5_all_stable() -> None:
    report = evaluate(k=5)
    assert report["summary"] == {"stable": 4, "flaky": 0, "broken": 0, "total": 4}
    assert all(c["passes"] == 5 for c in report["cases"])
    assert report["schema_version"] == 2
    assert report["harness_version"] == "2.0"
    assert report["git_sha"]  # 可复现元数据：至少能在 git 环境取到


def test_inject_flake_is_detected() -> None:
    baseline = evaluate(k=5)
    injected = evaluate(k=5, inject_flake=2)
    assert baseline["summary"]["flaky"] == 0
    assert injected["summary"]["flaky"] == 1  # 注入一次失败 → 1 个 case 变 flaky
    g_prd = next(c for c in injected["cases"] if c["id"] == "G-PRD")
    assert g_prd["passes"] == 4
    assert "注入" in str(g_prd["failures"])


def test_behavior_assertion_catches_structural_defect() -> None:
    # 断言的是行为契约：缺字段必须被抓，不管内容写得多漂亮。
    case = GOLDEN_CASES[0]  # G-PRD: title/background/requirements/out_of_scope
    ok, failures = run_case(case)
    assert ok
    # 直接拿断言函数验一个缺字段的变体（变异验证思路）
    bad = {"title": "x", "background": "y"}
    triggered = [name for name, predicate in case.assertions if not predicate(bad)]
    assert "四要素齐" in triggered
    assert "需求条目非空" in triggered


def test_tdd_flow_requires_actual_fix(monkeypatch) -> None:
    ok, failures = run_tdd_flow()
    assert ok, failures

    # 变异验证：让两轮返回同一份内容 → 必须报「未发生修复」
    original = agent_eval.resolve_response

    def same_both_rounds(scenario, round_no, responses):  # noqa: ANN001
        return original(scenario, 1, responses)

    monkeypatch.setattr(agent_eval, "resolve_response", same_both_rounds)
    ok, failures = run_tdd_flow()
    assert not ok
    assert any("未发生修复" in item for item in failures)


def test_compare_baseline_flags_regression() -> None:
    current = evaluate(k=2)
    baseline = copy.deepcopy(current)
    for case in baseline["cases"]:
        if case["id"] == "G-PRD":
            case["status"] = "stable"
            case["pass_rate"] = 1.0
    # 当前把 G-PRD 改成 flaky，模拟能力退化
    for case in current["cases"]:
        if case["id"] == "G-PRD":
            case["status"] = "flaky"
            case["pass_rate"] = 0.5
    drift = compare_baseline(current, baseline)
    assert drift["regressions"] == 1
    assert drift["changes"][0]["id"] == "G-PRD"
    assert drift["changes"][0]["change"] == "regression"


def test_main_strict_fails_on_injected_flake(tmp_path: Path) -> None:
    out = tmp_path / "eval.json"
    code = main(["--k", "2", "--inject-flake", "1", "--no-baseline", "--strict", "--out", str(out)])
    assert code == 2
    assert out.is_file()
