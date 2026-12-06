# 17 · 可观测性与 SLO

> 回答两个问题：**系统现在健康吗**（可观测），**它够快够稳吗**（SLO）。
> 两者的数据来自同一处：`.spec/metrics/stage-events-*.jsonl` 与进程内指标注册表。

## 1. 为什么自建

见 [ADR-016](./adr/016-自建可观测性内核.md)：`prometheus_client` / OTel SDK 与
「零运行时依赖」冲突（[ADR-001](./adr/001-零运行时依赖.md)）。本项目只需要三样东西：
计数器、仪表、直方图，外加一个 Prometheus 文本导出。`specflow/observability.py` 约 300 行就够。

## 2. 指标清单

| 指标 | 类型 | 标签 | 含义 |
|---|---|---|---|
| `specflow_stage_total` | Counter | `stage`、`result` | 阶段执行次数（`ok`/`error`） |
| `specflow_stage_duration_seconds` | Histogram | `stage` | 阶段耗时分布 |
| `specflow_gate_rejections_total` | Counter | `stage`、`reason` | 门控拒绝次数（按原因分类） |
| `specflow_hook_denials_total` | Counter | `rule`、`event` | 规则拦截次数（D/A/C 规则编号） |
| `specflow_platform_calls_total` | Counter | `method`、`result` | 平台调用次数 |
| `specflow_breaker_trips_total` | Counter | `method:target` | 熔断触发次数 |
| `specflow_idempotency_hits_total` | Counter | `method` | 幂等命中次数 |
| `specflow_audit_writes_total` | Counter | `result` | 审计写入（`ok`/`contention`） |
| `specflow_tdd_rounds` | Histogram | — | TDD 收敛轮次分布 |

直方图桶是显式定义的（`DEFAULT_BUCKETS`），不做动态分位数——进程退出后内存指标即消失，
需要跨进程的数据看事件文件。

## 3. 结构化日志与 trace

- `log_event(event, **fields)` → `.spec/logs/specflow.jsonl`，一行一条 JSON；
- 每条带 `ts`、`level`、`event`，若在 span 内还带 `trace_id` 与 `span`；
- 一次命令对应一个 `trace_id`，其下的阶段、平台调用共享它 —— 排障时按 `trace_id` grep 即可串起全链路；
- 阶段事件单独写 `.spec/metrics/stage-events-<date>.jsonl`（SLO 的输入）：
  `{stage, command, result, duration_ms, exit_code, gate_failures, rounds, error}`。

**旁路原则**：任何 telemetry 写入失败只累加 dropped 计数，绝不抛异常影响主流程
（已用「metrics 目录被文件占位」的用例验证）。

## 4. 查看方式

```bash
python -m specflow metrics                       # Prometheus 文本（默认格式）
python -m specflow metrics --format json         # JSON 快照（便于脚本消费）
curl -s -H "Authorization: Bearer <token>" http://127.0.0.1:8765/metrics
python -m specflow slo --days 7                  # SLO 报告
python -m specflow slo --days 7 --fail-on-miss   # CI 用：未达标即 exit 2
```

> 进程内指标只反映**当前进程**。CLI 每次是独立进程，所以「跨历史的率与分位数」一律从
> `stage-events-*.jsonl` 计算（`specflow/slo.py` 就是这么做的）。

**抓取与告警**（B2 起）：`deploy/` 提供单机 compose（web + Prometheus + Alertmanager +
演示 webhook 接收器），Prometheus 以 query 参数带 `specflow web --token` 的同一令牌抓取
`/metrics`，告警规则只引用真实事件指标（`specflow_stage_runs_total`），详见
[ADR-026](./adr/026-部署形态单机compose与告警通道.md)。

## 5. SLO 定义与计算

| SLO | 类型 | 目标 | 分母 |
|---|---|---|---|
| `stage_success_rate` | ratio | ≥ 95% | 所有阶段执行 |
| `gate_false_reject_rate` | ratio | ≤ 10%（同一阶段连续拒绝 ≥3 次视为误拒） | 被拒绝的阶段 |
| `stage_latency_p95` | latency | P95 ≤ 60s（mock 模式） | `result=ok` 的阶段 |
| `tdd_convergence` | convergence | ≥ 90% 在 3 轮内收敛 | 仅 S5 阶段事件 |

**错误预算**：`预算 = 1 - 目标`。例如成功率 95% → 允许 5% 失败。
**燃尽率**（burn rate）= `实际失败率 / 预算`：> 1 表示已在超支，> 10 表示严重超支。

**样本下限**：样本少于 `MIN_SAMPLES`（10）时输出「样本不足，不判定」，而不是给一个
看起来确定的百分比 —— 3 次里失败 1 次不等于 33% 失败率。

## 6. 与 `doctor` 的分工

| 工具 | 视角 | 回答 |
|---|---|---|
| `specflow doctor` | **快照**自检 | 配置是否合法、产物是否齐、审计链现在完整吗 |
| `specflow metrics` | **运行时**指标 | 现在进程里的计数器/直方图 |
| `specflow slo` | **历史**汇总 | 过去 N 天的成功率、P95、燃尽率 |

三者互补，不互相替代。

## 7. 边界

- 没有分布式追踪（无 W3C `traceparent` 传播），单进程内串联够用；
- 没有 metrics 持久化：进程退出即丢，跨进程靠事件文件重算；
- Prometheus 文本格式是手写的，形状由测试锁定，但只覆盖基础类型，不支持 exemplars / native histograms；
- 高基数风险由 `MAX_SERIES` 兜住（超限的序列被丢弃并计数），不会无限增长；
- 抓取/告警是**演示档**：单机 compose + webhook→JSONL 接收器，不承诺与监控平台
  （alertmanager 之外的 PagerDuty 等）的现成集成；`docker compose config` 已校验，
  本机 daemon 不可用时"镜像可起"以结构断言 + schema 校验代替（ADR-026 验证边界）。

## 8. 相关

- [ADR-016 自建可观测性内核](./adr/016-自建可观测性内核.md)
- [ADR-017 性能基线与批量审计写入](./adr/017-性能基线与批量审计写入.md)
- [16 灾备与恢复演练](./16-灾备与恢复演练.md)
