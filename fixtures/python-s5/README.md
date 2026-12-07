# python-s5 — S5 实测夹具（Python 栈）

与 `go-s5` / `node-s5` 同规模：一个待实现函数 + pytest 配置，用来跑
`scripts/live_s5_probe.py --lang python`，验证 live 模型在 Python 栈上能否
按 TDD 两阶段（先写测试、再写实现）收敛。

## 待实现

`src/visit_plan/parse_date.py::parse_plan_date(raw) -> datetime.date`

验收点：

1. `parse_plan_date("2026-11-01")` 返回 `datetime.date(2026, 11, 1)`；
2. 空白字符串（空串、纯空格）抛 `ValueError`；
3. `2026/11/01` 这类非 ISO 格式抛 `ValueError`。

## 为什么单独一个夹具

`fixtures/demo-repo` 的 `import_plans` 是 4 个验收点的较大任务，用来做 CLI 全链路演示；
拿它跑 3 轮 S5 时，任务规模与 Go/Node 的「单函数 3 条验收」不可比，测出来的
是「任务有多大」，不是「模型会不会按栈写代码」。这里的单函数版本只做同口径对照。
