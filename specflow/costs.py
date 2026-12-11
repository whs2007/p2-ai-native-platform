"""成本硬闸与租户计量（生产就绪批次 B）。

三条设计红线（每一条都对应一个"不这么做就会怎样"）：

1. **记账点唯一**：所有 LLM 调用都经 `get_llm()`，Guard 只包这一层，
   不在 9 个阶段里各插一份记账代码——漏一处就少记一笔，账永远对不上。
2. **闸在调用前**：先算「已花 + 本次预估」，超预算抛 `BudgetExceeded`（退出码 2），
   HTTP 一次都不发。事后统计拦不住已经花掉的钱。
3. **不编造价格**：价格表外置（`.spec/pricing.json`），缺表或模型未定价时
   记 `priced=False`、金额记 0、**只告警不阻断**——猜一个价格比不记账更危险。

记账与主流程的关系是**旁路**：落盘失败只累计 `write_errors`，绝不因为记账失败
把一次已经花过钱的调用判成失败（与 provenance 同纪律）。
"""

from __future__ import annotations

import contextvars
import json
import sys
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from specflow.errors import BudgetExceeded, UsageError
from specflow.util import append_jsonl, estimate_tokens, load_json, now_iso, today_stamp

__all__ = [
    "AGGREGATE_FIELDS",
    "Budget",
    "BudgetDecision",
    "CostGuard",
    "CostLedger",
    "CostRecord",
    "ModelPrice",
    "PriceTable",
    "aggregate",
    "bind_cost_context",
    "current_cost_context",
    "estimate_call",
    "evaluate_budget",
    "load_price_table",
    "price_table_template",
    "set_cost_context",
]

_PER_1K = 1000.0
#: 预估完成 token 至少按这个数算（短 prompt 也可能被要求输出完整 JSON）
_MIN_COMPLETION_ESTIMATE = 256
AGGREGATE_FIELDS = ("tenant", "project", "stage", "model", "mode", "day", "scenario")

# 价格表中单位 -> 归一化到「每 1K token」的除数
_UNIT_DIVISOR = {
    "per_1k_tokens": 1000.0,
    "per_1m_tokens": 1_000_000.0,
    "per_token": 1.0,
}


# ---------------------------------------------------------------------- #
# 调用上下文：租户 / 项目 / 阶段
# ---------------------------------------------------------------------- #
#: 用 ContextVar 传递维度，而不是往 LLMClient.complete 签名里加参数——
#: 协议一改，所有实现和替身都得跟着改；而记账维度属于横切关注点。
_CONTEXT: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "specflow_cost_context", default=None
)


def set_cost_context(
    *,
    stage: str | None = None,
    tenant: str | None = None,
    project: str | None = None,
    scenario: str | None = None,
) -> dict[str, str]:
    """就地更新维度（不还原）。用于 runner 每个阶段入口一行。"""
    current = dict(_CONTEXT.get() or {})
    for key, value in (
        ("stage", stage),
        ("tenant", tenant),
        ("project", project),
        ("scenario", scenario),
    ):
        if value is not None:
            current[key] = str(value)
    _CONTEXT.set(current)
    return current


@contextmanager
def bind_cost_context(
    *,
    stage: str | None = None,
    tenant: str | None = None,
    project: str | None = None,
    scenario: str | None = None,
) -> Iterator[dict[str, str]]:
    """临时绑定维度，退出时还原（测试与嵌套调用用）。"""
    token = _CONTEXT.set(dict(_CONTEXT.get() or {}))
    try:
        yield set_cost_context(stage=stage, tenant=tenant, project=project, scenario=scenario)
    finally:
        _CONTEXT.reset(token)


def current_cost_context() -> dict[str, str]:
    return dict(_CONTEXT.get() or {})


# ---------------------------------------------------------------------- #
# 价格表
# ---------------------------------------------------------------------- #
@dataclass(frozen=True)
class ModelPrice:
    """单价，单位统一为「每 1K token」。"""

    prompt: float
    completion: float

    def cost(self, prompt_tokens: int, completion_tokens: int) -> float:
        return (
            max(0, int(prompt_tokens)) * self.prompt + max(0, int(completion_tokens)) * self.completion
        ) / _PER_1K


@dataclass
class PriceTable:
    """从 `.spec/pricing.json`（或 `SPECFLOW_PRICING` 指定的文件）读出的价目表。"""

    currency: str = "CNY"
    updated_at: str = ""
    models: dict[str, ModelPrice] = field(default_factory=dict)
    wildcard: ModelPrice | None = None
    source: str = ""  # 来源文件路径；空 = 未配置
    warnings: list[str] = field(default_factory=list)

    @property
    def configured(self) -> bool:
        return bool(self.models) or self.wildcard is not None

    def price_for(self, model: str) -> ModelPrice | None:
        """精确匹配优先，其次 `*` 通配；都没有则返回 None（= 未定价）。"""
        key = (model or "").strip()
        if key and key in self.models:
            return self.models[key]
        # 常见别名：qwen-plus-2025-01-01 → qwen-plus（按最长前缀匹配）
        if key:
            candidates = [name for name in self.models if name and key.startswith(name)]
            if candidates:
                return self.models[max(candidates, key=len)]
        return self.wildcard

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "currency": self.currency,
            "updated_at": self.updated_at,
            "configured": self.configured,
            "models": {
                name: {"prompt_per_1k": price.prompt, "completion_per_1k": price.completion}
                for name, price in sorted(self.models.items())
            },
            "wildcard": (
                {
                    "prompt_per_1k": self.wildcard.prompt,
                    "completion_per_1k": self.wildcard.completion,
                }
                if self.wildcard
                else None
            ),
            "warnings": list(self.warnings),
        }


def _as_price(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number < 0 or number != number:  # NaN 也算非法
        return None
    return number


def _parse_price_pair(
    raw: Mapping[str, Any], divisor: float, name: str, warnings: list[str]
) -> ModelPrice | None:
    prompt_raw = raw.get("prompt_per_1k", raw.get("prompt", raw.get("input")))
    completion_raw = raw.get("completion_per_1k", raw.get("completion", raw.get("output")))
    prompt = _as_price(prompt_raw)
    completion = _as_price(completion_raw)
    if prompt is None or completion is None:
        warnings.append(f"价格表条目 {name} 缺少有效的 prompt/completion 单价，已忽略")
        return None
    return ModelPrice(prompt=prompt * 1000.0 / divisor, completion=completion * 1000.0 / divisor)


def load_price_table(settings: Any) -> PriceTable:
    """读取价目表；缺失返回空表（configured=False），不抛异常。

    为什么缺失不抛：成本控制是**增量能力**，让没配价格表的老仓库直接跑不动，
    等于用"合规"换"不可用"。缺失的正确表现是"记 token、不记钱、报表里标明未定价"。
    """
    path = _pricing_path(settings)
    if path is None or not Path(path).exists():
        return PriceTable()
    try:
        data = load_json(Path(path), None)
    except UsageError as exc:
        table = PriceTable(source=str(path))
        table.warnings.append(f"价格表无法解析：{exc}")
        return table
    if not isinstance(data, Mapping):
        table = PriceTable(source=str(path))
        table.warnings.append("价格表顶层必须是 JSON 对象，已忽略")
        return table

    warnings: list[str] = []
    unit = str(data.get("unit") or "per_1k_tokens").strip()
    divisor = _UNIT_DIVISOR.get(unit)
    if divisor is None:
        warnings.append(f"未知计价单位 {unit}，按 per_1k_tokens 处理")
        divisor = 1000.0

    models: dict[str, ModelPrice] = {}
    wildcard: ModelPrice | None = None
    raw_models = data.get("models")
    if isinstance(raw_models, Mapping):
        for name, raw in raw_models.items():
            if not isinstance(raw, Mapping):
                warnings.append(f"价格表条目 {name} 不是对象，已忽略")
                continue
            parsed = _parse_price_pair(raw, divisor, str(name), warnings)
            if parsed is None:
                continue
            if str(name) == "*":
                wildcard = parsed
            else:
                models[str(name)] = parsed
    elif raw_models is not None:
        warnings.append("models 字段必须是对象（模型名 → 单价），已忽略")

    return PriceTable(
        currency=str(data.get("currency") or "CNY").strip() or "CNY",
        updated_at=str(data.get("updated_at") or "").strip(),
        models=models,
        wildcard=wildcard,
        source=str(path),
        warnings=warnings,
    )


def _pricing_path(settings: Any) -> Path | None:
    explicit = str(getattr(settings, "pricing_path", "") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    spec_dir = getattr(settings, "spec_dir", None)
    return Path(spec_dir) / "pricing.json" if spec_dir is not None else None


def price_table_template(currency: str = "CNY") -> dict[str, Any]:
    """`specflow cost pricing --write-example` 写出的模板。

    故意**不预填任何数字**：价格随合同与折扣变化，内置一份"参考价"会让
    报表看起来精确、实际是错的——这比空表更危险。
    """
    return {
        "currency": currency,
        "unit": "per_1k_tokens",
        "updated_at": None,
        "note": (
            "单价按 1K token 计。请按你的合同/账单填写并更新 updated_at；"
            "未填的模型只记 token 不记金额（报表标为未定价），不阻断调用。"
        ),
        "models": {
            "deepseek-chat": {"prompt_per_1k": None, "completion_per_1k": None},
            "*": {"prompt_per_1k": None, "completion_per_1k": None},
        },
    }


# ---------------------------------------------------------------------- #
# 账本
# ---------------------------------------------------------------------- #
def _int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _float(value: Any) -> float:
    try:
        number = float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return number if number == number else 0.0


@dataclass
class CostRecord:
    """一次 LLM 调用的账单行。字段只增不改——历史 jsonl 必须永远可读。"""

    ts: str
    tenant: str
    project: str
    stage: str
    scenario: str
    model: str
    mode: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    amount: float
    currency: str
    billable: bool
    priced: bool
    cached: bool = False
    estimate_amount: float = 0.0

    @property
    def day(self) -> str:
        return self.ts[:10]

    @property
    def month(self) -> str:
        return self.ts[:7]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "tenant": self.tenant,
            "project": self.project,
            "stage": self.stage,
            "scenario": self.scenario,
            "model": self.model,
            "mode": self.mode,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "amount": round(self.amount, 6),
            "currency": self.currency,
            "billable": self.billable,
            "priced": self.priced,
            "cached": self.cached,
            "estimate_amount": round(self.estimate_amount, 6),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CostRecord:
        return cls(
            ts=str(data.get("ts") or ""),
            tenant=str(data.get("tenant") or "default"),
            project=str(data.get("project") or ""),
            stage=str(data.get("stage") or "unknown"),
            scenario=str(data.get("scenario") or ""),
            model=str(data.get("model") or ""),
            mode=str(data.get("mode") or ""),
            prompt_tokens=_int(data.get("prompt_tokens")),
            completion_tokens=_int(data.get("completion_tokens")),
            total_tokens=_int(data.get("total_tokens")),
            amount=_float(data.get("amount")),
            currency=str(data.get("currency") or "CNY"),
            billable=bool(data.get("billable")),
            priced=bool(data.get("priced")),
            cached=bool(data.get("cached")),
            estimate_amount=_float(data.get("estimate_amount")),
        )


class CostLedger:
    """按天分文件的追加账本：`.spec/metrics/cost-<YYYYMMDD>.jsonl`。

    为什么按天分文件而不是一个 JSON：并发追加时单文件 JSON 必须读改写，
    天然有竞态；jsonl 追加是 O(1)，且坏一行只丢一行，不影响整个账本。
    """

    def __init__(self, spec_dir: Path | str, *, currency: str = "CNY") -> None:
        self.spec_dir = Path(spec_dir)
        self.currency = currency

    @property
    def dir(self) -> Path:
        return self.spec_dir / "metrics"

    def path_for(self, stamp: str | None = None) -> Path:
        return self.dir / f"cost-{stamp or today_stamp()}.jsonl"

    def record(self, record: CostRecord) -> Path:
        path = self.path_for()
        append_jsonl(path, record.to_dict())
        return path

    def files(self) -> list[Path]:
        if not self.dir.exists():
            return []
        return sorted(self.dir.glob("cost-*.jsonl"))

    def entries(self, *, days: int | None = None) -> tuple[list[CostRecord], list[str]]:
        """读取账本，返回 (记录, 损坏行说明)。

        `days=N` 只读最近 N 天（按文件名日期前缀裁剪），避免账本变大后
        每次预算检查都全量扫描。
        """
        cutoff: date | None = None
        if days is not None and days > 0:
            cutoff = date.today() - timedelta(days=days - 1)
        records: list[CostRecord] = []
        problems: list[str] = []
        for path in self.files():
            if cutoff is not None:
                day = _day_from_name(path.name)
                if day is not None and day < cutoff:
                    continue
            try:
                text = path.read_text(encoding="utf-8")
            except OSError as exc:  # pragma: no cover - 权限/占用
                problems.append(f"{path.name}：无法读取（{exc}）")
                continue
            for lineno, line in enumerate(text.splitlines(), start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    problems.append(f"{path.name}:{lineno} 不是合法 JSON，已跳过")
                    continue
                if isinstance(data, Mapping):
                    records.append(CostRecord.from_dict(data))
                else:
                    problems.append(f"{path.name}:{lineno} 不是对象，已跳过")
        records.sort(key=lambda item: item.ts)
        return records, problems


def _day_from_name(name: str) -> date | None:
    stamp = name.replace("cost-", "").replace(".jsonl", "")
    try:
        return datetime.strptime(stamp, "%Y%m%d").date()
    except ValueError:
        return None


def _project_name(settings: Any) -> str:
    """项目名只取目录名：账单里出现绝对路径既没意义，又泄露了本机目录结构。"""
    project_dir = getattr(settings, "project_dir", None)
    if not project_dir:
        return ""
    try:
        return Path(str(project_dir)).name
    except (TypeError, ValueError):  # pragma: no cover - 防御性
        return ""


# ---------------------------------------------------------------------- #
# 预算
# ---------------------------------------------------------------------- #
@dataclass(frozen=True)
class Budget:
    daily: float = 0.0
    monthly: float = 0.0
    currency: str = "CNY"

    @property
    def enabled(self) -> bool:
        return self.daily > 0 or self.monthly > 0


@dataclass
class BudgetDecision:
    currency: str
    spent_today: float
    spent_month: float
    daily_limit: float
    monthly_limit: float
    estimate: float
    blocked: bool = False
    scope: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "currency": self.currency,
            "spent_today": round(self.spent_today, 6),
            "spent_month": round(self.spent_month, 6),
            "daily_limit": self.daily_limit,
            "monthly_limit": self.monthly_limit,
            "estimate": round(self.estimate, 6),
            "blocked": self.blocked,
            "scope": self.scope,
            "reason": self.reason,
        }


def evaluate_budget(
    records: Iterable[CostRecord],
    budget: Budget,
    estimate: float,
    *,
    today: str | None = None,
) -> BudgetDecision:
    """算「已花 + 本次预估」是否越线。

    日预算与月预算是**两个独立的闸**：月预算管趋势，日预算管失控
    （一次循环重跑烧掉整月额度是最常见的翻车方式）。
    """
    today = today or date.today().isoformat()
    month = today[:7]
    spent_today = 0.0
    spent_month = 0.0
    for record in records:
        if not record.billable:
            continue
        if record.month == month:
            spent_month += record.amount
            if record.day == today:
                spent_today += record.amount
    return _decide(budget, spent_today, spent_month, estimate, currency=budget.currency)


def _decide(
    budget: Budget, spent_today: float, spent_month: float, estimate: float, *, currency: str
) -> BudgetDecision:
    decision = BudgetDecision(
        currency=currency,
        spent_today=spent_today,
        spent_month=spent_month,
        daily_limit=budget.daily,
        monthly_limit=budget.monthly,
        estimate=estimate,
    )
    if budget.daily > 0 and spent_today + estimate > budget.daily:
        decision.blocked = True
        decision.scope = "daily"
        decision.reason = (
            f"今日已花 {spent_today:.4f} + 本次预估 {estimate:.4f} > 日预算 {budget.daily:.2f} {currency}"
        )
    elif budget.monthly > 0 and spent_month + estimate > budget.monthly:
        decision.blocked = True
        decision.scope = "monthly"
        decision.reason = (
            f"本月已花 {spent_month:.4f} + 本次预估 {estimate:.4f} > 月预算 {budget.monthly:.2f} {currency}"
        )
    return decision


# ---------------------------------------------------------------------- #
# 预估
# ---------------------------------------------------------------------- #
def estimate_prompt_tokens(messages: Sequence[Mapping[str, Any]]) -> int:
    """按字符构成估算 prompt token（与 `util.estimate_tokens` 同一把尺）。"""
    total = 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            total += estimate_tokens(content)
        elif isinstance(content, Sequence):
            total += estimate_tokens(json.dumps(content, ensure_ascii=False))
        total += 4  # 每条消息的 role/分隔开销
    return total


def estimate_call(
    price: ModelPrice | None, prompt_tokens: int, *, completion_tokens: int | None = None
) -> float:
    """本次调用的预估金额；无价格返回 0（并让上层标记 priced=False）。"""
    if price is None:
        return 0.0
    if completion_tokens is None:
        completion_tokens = max(_MIN_COMPLETION_ESTIMATE, prompt_tokens // 4)
    return price.cost(prompt_tokens, completion_tokens)


# ---------------------------------------------------------------------- #
# Guard：调用前闸 + 调用后记账
# ---------------------------------------------------------------------- #
class CostGuard:
    """包在 `LLMClient` 外面的成本守卫（装饰器，协议不变）。"""

    def __init__(
        self,
        inner: Any,
        settings: Any,
        *,
        ledger: CostLedger | None = None,
        prices: PriceTable | None = None,
        budget: Budget | None = None,
    ) -> None:
        self.inner = inner
        self.settings = settings
        self.currency = str(getattr(settings, "cost_currency", "CNY") or "CNY")
        self.ledger = ledger or CostLedger(settings.spec_dir, currency=self.currency)
        self.prices = prices if prices is not None else load_price_table(settings)
        self.budget = budget or Budget(
            daily=_float(getattr(settings, "cost_budget_daily", 0.0)),
            monthly=_float(getattr(settings, "cost_budget_monthly", 0.0)),
            currency=self.currency,
        )
        self.calls = 0
        self.write_errors = 0
        self.warnings: list[str] = list(self.prices.warnings)
        self.last_decision: BudgetDecision | None = None
        self._spent: tuple[float, float] | None = None

    # 透明代理：阶段代码可能读 `.mode` 之类，不该因为包了一层就读不到
    def __getattr__(self, name: str) -> Any:
        if name in {"inner", "settings"} or name.startswith("__"):
            raise AttributeError(name)
        return getattr(self.__dict__["inner"], name)

    def complete(
        self,
        messages: list[dict[str, str]],
        *,
        schema: Mapping[str, Any] | None = None,
        scenario: str | None = None,
        round: int | None = None,
        temperature: float | None = None,
    ) -> Any:
        model = str(getattr(self.settings, "llm_model", "") or "")
        prompt_tokens = estimate_prompt_tokens(messages)
        price = self.prices.price_for(model)
        if price is None and self.budget.enabled:
            self._warn_once(
                f"pricing-missing:{model}",
                f"模型 {model or '(未配置)'} 未在价格表中定价：本次只记 token 不记金额，"
                "预算无法对其生效（执行 specflow cost pricing --write-example 后填写单价）",
            )
        estimated = estimate_call(price, prompt_tokens)

        # ---- 闸：调用前 ----
        if self.budget.enabled:
            decision = self._decide(estimated)
            self.last_decision = decision
            if decision.blocked:
                raise BudgetExceeded(
                    f"LLM 花费已触顶，本次调用未发起：{decision.reason}",
                    hint=(
                        "调高预算（SPECFLOW_BUDGET_DAILY / SPECFLOW_BUDGET_MONTHLY）后重跑；"
                        "或执行 specflow cost report 定位是哪个阶段烧的钱"
                    ),
                )

        result = self.inner.complete(
            messages, schema=schema, scenario=scenario, round=round, temperature=temperature
        )
        self.calls += 1
        self._record(result, model=model, price=price, estimated=estimated, scenario=scenario)
        return result

    # ------------------------------------------------------------------ #
    def _decide(self, estimate: float) -> BudgetDecision:
        spent_today, spent_month = self._spent_totals()
        decision = _decide(self.budget, spent_today, spent_month, estimate, currency=self.currency)
        return decision

    def _spent_totals(self) -> tuple[float, float]:
        """本进程内缓存，避免每次调用都全量扫账本。"""
        if self._spent is None:
            records, _ = self.ledger.entries(days=32)
            decision = evaluate_budget(records, self.budget, 0.0)
            self._spent = (decision.spent_today, decision.spent_month)
        return self._spent

    def _record(
        self, result: Any, *, model: str, price: ModelPrice | None, estimated: float, scenario: str | None
    ) -> None:
        usage = dict(getattr(result, "usage", None) or {})
        prompt_tokens = _int(usage.get("prompt_tokens"))
        completion_tokens = _int(usage.get("completion_tokens"))
        total_tokens = _int(usage.get("total_tokens")) or (prompt_tokens + completion_tokens)
        mode = str(getattr(result, "mode", "") or "")
        cached = bool(getattr(result, "cached", False))
        billable = mode == "live" and not cached
        # 结算用**响应里回报的模型**定价（服务端可能返回带日期的快照名），
        # 拿不到再退回请求模型：预估与结算用两套名字，账才对得上。
        record_model = str(getattr(result, "model", "") or model)
        effective_price = self.prices.price_for(record_model) or price
        amount = 0.0
        priced = effective_price is not None
        if billable and effective_price is not None:
            amount = effective_price.cost(prompt_tokens, completion_tokens)
        context = current_cost_context()
        record = CostRecord(
            ts=now_iso(),
            tenant=str(context.get("tenant") or getattr(self.settings, "tenant", "default") or "default"),
            project=str(context.get("project") or _project_name(self.settings)),
            stage=str(context.get("stage") or "unknown"),
            scenario=str(scenario or context.get("scenario") or ""),
            model=str(getattr(result, "model", "") or model),
            mode=mode,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            amount=amount,
            currency=self.currency,
            billable=billable,
            priced=priced,
            cached=cached,
            estimate_amount=estimated,
        )
        try:
            self.ledger.record(record)
        except Exception as exc:  # 记账旁路：绝不因记账失败推翻已发生的调用
            self.write_errors += 1
            self._warn_once(f"ledger-write:{type(exc).__name__}", f"成本账本写入失败：{exc}")
            return
        if self._spent is not None and billable:
            self._spent = (self._spent[0] + amount, self._spent[1] + amount)

    def _warn_once(self, key: str, message: str) -> None:
        marker = f"__warned_{key}"
        if self.__dict__.get(marker):
            return
        self.__dict__[marker] = True
        self.warnings.append(message)
        print(f"[specflow] 成本：{message}", file=sys.stderr)


# ---------------------------------------------------------------------- #
# 聚合
# ---------------------------------------------------------------------- #
def aggregate(records: Iterable[CostRecord], by: str = "tenant") -> list[dict[str, Any]]:
    """按维度聚合成报表行，金额降序（谁花的钱最多一眼可见）。"""
    if by not in AGGREGATE_FIELDS:
        raise UsageError(f"--by 只支持 {', '.join(AGGREGATE_FIELDS)}，收到 {by}")
    buckets: dict[str, dict[str, Any]] = {}
    currency = "CNY"
    for record in records:
        key = str(getattr(record, by) or "-")
        bucket = buckets.setdefault(
            key,
            {
                "key": key,
                "calls": 0,
                "billable_calls": 0,
                "cached_calls": 0,
                "unpriced_calls": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "amount": 0.0,
                "currency": record.currency,
            },
        )
        currency = record.currency or currency
        bucket["calls"] += 1
        bucket["prompt_tokens"] += record.prompt_tokens
        bucket["completion_tokens"] += record.completion_tokens
        bucket["total_tokens"] += record.total_tokens
        bucket["amount"] += record.amount if record.billable else 0.0
        if record.cached:
            bucket["cached_calls"] += 1
        elif record.billable:
            bucket["billable_calls"] += 1
        if not record.priced and record.billable:
            bucket["unpriced_calls"] += 1
    rows = list(buckets.values())
    for row in rows:
        row["amount"] = round(row["amount"], 6)
        row["currency"] = currency
    rows.sort(key=lambda row: (-row["amount"], -row["total_tokens"], row["key"]))
    return rows
