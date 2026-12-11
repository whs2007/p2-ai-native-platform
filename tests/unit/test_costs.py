"""成本硬闸与租户计量（批次 B）测试。

设计取向：每个用例都在验一条**可被违反的契约**，而不是"跑通不报错"。
最关键的两个：
- 超预算时 `inner.calls == 0`（闸在调用前，不是事后统计）；
- 未定价时**不阻断**只告警（猜价格比不记账更危险）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import make_settings, run_cli

from specflow.costs import (
    Budget,
    CostGuard,
    CostLedger,
    CostRecord,
    ModelPrice,
    aggregate,
    bind_cost_context,
    estimate_call,
    evaluate_budget,
    load_price_table,
    price_table_template,
)
from specflow.errors import BudgetExceeded, GateBlocked
from specflow.llm.base import LLMResult
from specflow.util import dump_json, now_iso

PRICED = {"deepseek-chat": {"prompt_per_1k": 0.001, "completion_per_1k": 0.002}}


# ---------------------------------------------------------------------- #
# 工具
# ---------------------------------------------------------------------- #
def _write_pricing(repo: Path, payload: dict) -> Path:
    path = repo / ".spec" / "pricing.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    dump_json(path, payload)
    return path


def _pricing(models: dict | None = None, **extra) -> dict:
    data = {
        "currency": "CNY",
        "unit": "per_1k_tokens",
        "updated_at": "2026-12-01",
        "models": PRICED if models is None else models,
    }
    data.update(extra)
    return data


class FakeLLM:
    """假的 live/mock 客户端：只数调用次数、返回固定 usage。"""

    def __init__(self, *, usage=None, model="deepseek-chat", mode="live", cached=False):
        self.calls = 0
        self.usage = dict(usage or {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500})
        self.model = model
        self.mode = mode
        self.cached = cached

    def complete(self, messages, *, schema=None, scenario=None, round=None, temperature=None):
        self.calls += 1
        return LLMResult(
            text="{}",
            data={},
            usage=dict(self.usage),
            model=self.model,
            mode=self.mode,
            elapsed_ms=1,
            cached=self.cached,
        )


def _guard(repo: Path, inner=None, **overrides) -> CostGuard:
    # 显式钉住模型名：开发机的 .env 可能设了别的模型，价格表就对不上了
    overrides.setdefault("LLM_MODEL", "deepseek-chat")
    settings = make_settings(repo, **overrides)
    return CostGuard(inner or FakeLLM(), settings)


def _seed(repo: Path, *, amount: float, tenant="default", stage="S2", model="deepseek-chat") -> CostRecord:
    ledger = CostLedger(repo / ".spec")
    record = CostRecord(
        ts=now_iso(),
        tenant=tenant,
        project=repo.name,
        stage=stage,
        scenario="tech_design",
        model=model,
        mode="live",
        prompt_tokens=1000,
        completion_tokens=500,
        total_tokens=1500,
        amount=amount,
        currency="CNY",
        billable=True,
        priced=True,
    )
    ledger.record(record)
    return record


# ---------------------------------------------------------------------- #
# 价格表
# ---------------------------------------------------------------------- #
def test_price_table_missing_is_not_an_error(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    table = load_price_table(settings)
    assert table.configured is False
    assert table.price_for("deepseek-chat") is None
    assert table.warnings == []


def test_price_table_parses_per_1k(tmp_path: Path) -> None:
    _write_pricing(tmp_path, _pricing())
    table = load_price_table(make_settings(tmp_path))
    assert table.configured is True
    assert table.updated_at == "2026-12-01"
    price = table.price_for("deepseek-chat")
    assert price == ModelPrice(prompt=0.001, completion=0.002)


def test_price_table_per_1m_unit_normalized(tmp_path: Path) -> None:
    _write_pricing(
        tmp_path,
        _pricing({"m1": {"prompt_per_1k": 2000.0, "completion_per_1k": 4000.0}}, unit="per_1m_tokens"),
    )
    table = load_price_table(make_settings(tmp_path))
    price = table.price_for("m1")
    assert price is not None
    assert price.prompt == pytest.approx(2.0)  # 2000 / 1M * 1K
    assert price.completion == pytest.approx(4.0)


def test_price_table_skips_invalid_entry_with_warning(tmp_path: Path) -> None:
    _write_pricing(
        tmp_path,
        _pricing(
            {"good": {"prompt_per_1k": 0.001, "completion_per_1k": 0.002}, "bad": {"prompt_per_1k": "x"}}
        ),
    )
    table = load_price_table(make_settings(tmp_path))
    assert "bad" not in table.models
    assert "good" in table.models
    assert any("bad" in warning for warning in table.warnings)


def test_price_table_matches_versioned_model_by_prefix(tmp_path: Path) -> None:
    _write_pricing(tmp_path, _pricing({"qwen-plus": {"prompt_per_1k": 0.01, "completion_per_1k": 0.02}}))
    table = load_price_table(make_settings(tmp_path))
    assert table.price_for("qwen-plus-2025-01-25") == ModelPrice(0.01, 0.02)


def test_price_table_wildcard_fallback(tmp_path: Path) -> None:
    _write_pricing(tmp_path, _pricing({"*": {"prompt_per_1k": 0.5, "completion_per_1k": 1.0}}))
    table = load_price_table(make_settings(tmp_path))
    assert table.wildcard == ModelPrice(0.5, 1.0)
    assert table.price_for("whatever-model") == ModelPrice(0.5, 1.0)


def test_price_table_corrupt_json_degrades_to_warning(tmp_path: Path) -> None:
    path = tmp_path / ".spec" / "pricing.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    table = load_price_table(make_settings(tmp_path))
    assert table.configured is False
    assert any("无法解析" in warning for warning in table.warnings)


def test_price_template_has_no_invented_numbers() -> None:
    """模板故意不预填价格：编一个"参考价"会让报表精确而错误。"""
    template = price_table_template()
    prices = [value for model in template["models"].values() for value in model.values() if value is not None]
    assert prices == []


# ---------------------------------------------------------------------- #
# 记账
# ---------------------------------------------------------------------- #
def test_guard_records_usage_and_amount_exactly(tmp_path: Path) -> None:
    _write_pricing(tmp_path, _pricing())
    inner = FakeLLM()
    guard = _guard(tmp_path, inner)
    guard.complete([{"role": "user", "content": "hi"}])

    records, problems = CostLedger(tmp_path / ".spec").entries()
    assert problems == []
    assert len(records) == 1
    record = records[0]
    assert (record.prompt_tokens, record.completion_tokens, record.total_tokens) == (1000, 500, 1500)
    # 1000*0.001/1000 + 500*0.002/1000 = 0.002
    assert record.amount == pytest.approx(0.002)
    assert record.billable is True and record.priced is True
    assert record.mode == "live"


def test_guard_records_mock_call_as_not_billable(tmp_path: Path) -> None:
    _write_pricing(tmp_path, _pricing())
    guard = _guard(tmp_path, FakeLLM(mode="mock"))
    guard.complete([{"role": "user", "content": "hi"}])

    record = CostLedger(tmp_path / ".spec").entries()[0][0]
    assert record.billable is False
    assert record.amount == 0.0
    assert record.total_tokens == 1500  # token 仍然要记：报表要看用量


def test_guard_cached_call_costs_nothing(tmp_path: Path) -> None:
    _write_pricing(tmp_path, _pricing())
    guard = _guard(tmp_path, FakeLLM(cached=True))
    guard.complete([{"role": "user", "content": "hi"}])

    record = CostLedger(tmp_path / ".spec").entries()[0][0]
    assert record.cached is True
    assert record.billable is False
    assert record.amount == 0.0


def test_guard_records_stage_from_context(tmp_path: Path) -> None:
    _write_pricing(tmp_path, _pricing())
    guard = _guard(tmp_path, FakeLLM())
    with bind_cost_context(stage="S3", tenant="team-a"):
        guard.complete([{"role": "user", "content": "hi"}])
    record = CostLedger(tmp_path / ".spec").entries()[0][0]
    assert record.stage == "S3"
    assert record.tenant == "team-a"


def test_bind_cost_context_restores_on_exit() -> None:
    with bind_cost_context(stage="S1"):
        from specflow.costs import current_cost_context

        assert current_cost_context()["stage"] == "S1"
    from specflow.costs import current_cost_context

    assert current_cost_context().get("stage") != "S1"


def test_guard_write_failure_does_not_break_call(tmp_path: Path, monkeypatch) -> None:
    """记账是旁路：账本写不进去，也不能把已经发生的调用判成失败。"""
    _write_pricing(tmp_path, _pricing())
    guard = _guard(tmp_path, FakeLLM())

    def boom(_record):
        raise OSError("disk full")

    monkeypatch.setattr(guard.ledger, "record", boom)
    result = guard.complete([{"role": "user", "content": "hi"}])
    assert result.text == "{}"
    assert guard.write_errors == 1


def test_guard_proxies_inner_attributes(tmp_path: Path) -> None:
    guard = _guard(tmp_path, FakeLLM(mode="mock"))
    assert guard.mode == "mock"


def test_ledger_skips_corrupt_line_and_reports(tmp_path: Path) -> None:
    ledger = CostLedger(tmp_path / ".spec")
    ledger.record(
        CostRecord(
            ts=now_iso(),
            tenant="t",
            project="p",
            stage="S2",
            scenario="",
            model="m",
            mode="live",
            prompt_tokens=1,
            completion_tokens=1,
            total_tokens=2,
            amount=0.1,
            currency="CNY",
            billable=True,
            priced=True,
        )
    )
    with ledger.path_for().open("a", encoding="utf-8") as handle:
        handle.write("{broken\n")

    records, problems = ledger.entries()
    assert len(records) == 1
    assert len(problems) == 1 and "不是合法 JSON" in problems[0]


# ---------------------------------------------------------------------- #
# 预算闸（最关键：调用前阻断）
# ---------------------------------------------------------------------- #
def test_budget_blocks_before_any_call(tmp_path: Path) -> None:
    _write_pricing(tmp_path, _pricing())
    inner = FakeLLM(usage={"prompt_tokens": 100000, "completion_tokens": 50000, "total_tokens": 150000})
    guard = _guard(tmp_path, inner, SPECFLOW_BUDGET_DAILY="0.0001")

    with pytest.raises(BudgetExceeded) as exc:
        guard.complete([{"role": "user", "content": "x" * 4000}])

    assert exc.value.exit_code == 2
    assert isinstance(exc.value, GateBlocked)
    assert inner.calls == 0, "闸必须在调用前生效：一次 HTTP 都不该发"
    assert "日预算" in exc.value.message


def test_budget_monthly_blocks_even_without_daily(tmp_path: Path) -> None:
    _write_pricing(tmp_path, _pricing())
    inner = FakeLLM()
    guard = _guard(tmp_path, inner, SPECFLOW_BUDGET_MONTHLY="0.0000001")
    with pytest.raises(BudgetExceeded) as exc:
        guard.complete([{"role": "user", "content": "x" * 4000}])
    assert "月预算" in exc.value.message
    assert inner.calls == 0


def test_budget_allows_call_when_under_limit(tmp_path: Path) -> None:
    _write_pricing(tmp_path, _pricing())
    inner = FakeLLM()
    guard = _guard(tmp_path, inner, SPECFLOW_BUDGET_DAILY="100")
    guard.complete([{"role": "user", "content": "hi"}])
    assert inner.calls == 1


def test_budget_counts_existing_ledger_spend(tmp_path: Path) -> None:
    """闸读的是账本累计，不是本进程内存——昨天/上一个进程花的钱也算。"""
    _write_pricing(tmp_path, _pricing())
    _seed(tmp_path, amount=0.0099)
    inner = FakeLLM()
    guard = _guard(tmp_path, inner, SPECFLOW_BUDGET_DAILY="0.01")

    with pytest.raises(BudgetExceeded):
        guard.complete([{"role": "user", "content": "x" * 4000}])
    assert inner.calls == 0


def test_unpriced_model_does_not_block_but_warns(tmp_path: Path, capsys) -> None:
    """没有价格表时不能阻断：缺配置就停摆，等于用合规换可用。"""
    inner = FakeLLM()
    guard = _guard(tmp_path, inner, SPECFLOW_BUDGET_DAILY="0.0001")
    guard.complete([{"role": "user", "content": "x" * 4000}])
    assert inner.calls == 1

    record = CostLedger(tmp_path / ".spec").entries()[0][0]
    assert record.priced is False
    assert record.amount == 0.0
    assert record.billable is True
    captured = capsys.readouterr()
    assert "未在价格表中定价" in captured.err


def test_unpriced_warning_printed_once(tmp_path: Path, capsys) -> None:
    guard = _guard(tmp_path, FakeLLM(), SPECFLOW_BUDGET_DAILY="1")
    for _ in range(3):
        guard.complete([{"role": "user", "content": "hi"}])
    assert capsys.readouterr().err.count("未在价格表中定价") == 1


# ---------------------------------------------------------------------- #
# 聚合与决策
# ---------------------------------------------------------------------- #
def test_aggregate_by_tenant_sums_amount_and_unpriced() -> None:
    base = {
        "ts": now_iso(),
        "project": "p",
        "stage": "S2",
        "scenario": "",
        "model": "m",
        "prompt_tokens": 100,
        "completion_tokens": 50,
        "total_tokens": 150,
        "currency": "CNY",
        "billable": True,
        "priced": True,
        "mode": "live",
    }
    records = [
        CostRecord(tenant="a", amount=0.5, **base),
        CostRecord(tenant="a", amount=0.0, **{**base, "priced": False}),
        CostRecord(tenant="b", amount=0.1, **base),
    ]
    rows = aggregate(records, "tenant")
    assert [row["key"] for row in rows] == ["a", "b"]
    assert rows[0]["amount"] == pytest.approx(0.5)
    assert rows[0]["calls"] == 2
    assert rows[0]["unpriced_calls"] == 1


def test_aggregate_rejects_unknown_dimension() -> None:
    from specflow.errors import UsageError

    with pytest.raises(UsageError):
        aggregate([], "planet")


def test_evaluate_budget_ignores_non_billable_records() -> None:
    base = {
        "ts": now_iso(),
        "tenant": "t",
        "project": "p",
        "stage": "S",
        "scenario": "",
        "model": "m",
        "prompt_tokens": 1,
        "completion_tokens": 1,
        "total_tokens": 2,
        "currency": "CNY",
        "priced": True,
    }
    records = [
        CostRecord(amount=99.0, billable=False, mode="mock", **base),
        CostRecord(amount=0.4, billable=True, mode="live", **base),
    ]
    decision = evaluate_budget(records, Budget(daily=1.0), 0.0)
    assert decision.spent_today == pytest.approx(0.4)
    assert decision.blocked is False


def test_estimate_call_uses_floor_for_completion() -> None:
    price = ModelPrice(prompt=1.0, completion=1.0)
    # prompt 100 token → 完成预估取 256 下限 → (100 + 256) / 1000
    assert estimate_call(price, 100) == pytest.approx(0.356)
    assert estimate_call(None, 100) == 0.0


# ---------------------------------------------------------------------- #
# 与 get_llm / CLI / doctor 的接线
# ---------------------------------------------------------------------- #
def test_get_llm_wraps_with_guard_and_can_be_disabled(tmp_path: Path) -> None:
    from specflow.llm import get_llm, reset_llm
    from specflow.llm.mock import MockLLM

    reset_llm()
    try:
        wrapped = get_llm(make_settings(tmp_path))
        assert isinstance(wrapped, CostGuard)
        assert isinstance(wrapped.inner, MockLLM)

        plain = get_llm(make_settings(tmp_path, SPECFLOW_COST="0"))
        assert isinstance(plain, MockLLM)
    finally:
        reset_llm()


def test_cli_cost_status_json_is_clean_without_ledger(inited_repo: Path) -> None:
    result = run_cli(inited_repo, "cost", "status", "--json")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["budget_enabled"] is False
    assert payload["spent_today"] == 0.0
    assert payload["calls"] == 0
    assert payload["pricing"]["configured"] is False


def test_cli_cost_report_by_stage(inited_repo: Path) -> None:
    _seed(inited_repo, amount=0.3, stage="S2")
    _seed(inited_repo, amount=0.1, stage="S4")
    result = run_cli(inited_repo, "cost", "report", "--by", "stage", "--json")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert [row["key"] for row in payload["rows"]] == ["S2", "S4"]
    assert payload["total_amount"] == pytest.approx(0.4)


def test_cli_cost_report_text_has_totals(inited_repo: Path) -> None:
    _seed(inited_repo, amount=0.3, tenant="team-a")
    result = run_cli(inited_repo, "cost", "report", "--by", "tenant")
    assert result.returncode == 0, result.stderr
    assert "team-a" in result.stdout
    assert "合计" in result.stdout


def test_cli_cost_pricing_write_example_is_idempotent(inited_repo: Path) -> None:
    first = run_cli(inited_repo, "cost", "pricing", "--write-example")
    assert first.returncode == 0, first.stderr
    path = inited_repo / ".spec" / "pricing.json"
    assert path.exists()

    original = path.read_text(encoding="utf-8")
    second = run_cli(inited_repo, "cost", "pricing", "--write-example")
    assert second.returncode == 0
    assert "已存在" in second.stdout
    assert path.read_text(encoding="utf-8") == original


def test_cli_cost_status_fail_on_budget(inited_repo: Path) -> None:
    _seed(inited_repo, amount=5.0)
    result = run_cli(
        inited_repo, "cost", "status", "--fail-on-budget", extra_env={"SPECFLOW_BUDGET_DAILY": "1"}
    )
    assert result.returncode == 2
    assert "已达预算上限" in result.stdout


def test_doctor_flags_over_budget(inited_repo: Path) -> None:
    from specflow.doctor import run_doctor

    _seed(inited_repo, amount=9.0)
    settings = make_settings(inited_repo, SPECFLOW_BUDGET_DAILY="1")
    report = run_doctor(settings)
    item = next(check for check in report["checks"] if check["name"] == "cost_budget")
    assert item["status"] == "FAIL"


def test_doctor_warns_when_budget_without_pricing(inited_repo: Path) -> None:
    from specflow.doctor import run_doctor

    settings = make_settings(inited_repo, SPECFLOW_BUDGET_DAILY="1")
    report = run_doctor(settings)
    item = next(check for check in report["checks"] if check["name"] == "cost_budget")
    assert item["status"] == "WARN"
    assert "未配置价格表" in item["detail"]


# ---------------------------------------------------------------------- #
# 端到端：真跑一个阶段，账本里要出现对应阶段的记录
# ---------------------------------------------------------------------- #
def test_stage_run_writes_cost_record_with_stage(inited_repo: Path) -> None:
    """经 runner 真跑阶段，验证阶段名确实被注入（否则报表永远只有 unknown）。"""
    assert run_cli(inited_repo, "run", "/project-init").returncode == 0
    result = run_cli(inited_repo, "run", "/domain-input")
    assert result.returncode == 0, result.stderr

    ledger = CostLedger(inited_repo / ".spec")
    records, _ = ledger.entries()
    assert records, "阶段执行后账本不应为空"
    assert any(record.stage and record.stage != "unknown" for record in records)
    assert all(record.mode == "mock" and record.billable is False for record in records)
