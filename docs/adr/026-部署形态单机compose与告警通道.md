# ADR-026：部署形态——单机多容器 compose，不做 K8s

状态：已采纳 ｜ 日期：2026-12-06 ｜ 关联：ADR-001（零依赖）、ADR-016（可观测性）、[对齐矩阵 #42 #44]

## 背景

可观测性内核（指标注册表 + Prometheus 文本出口 + `/metrics` 端点）自 ADR-016 起已落地，
但止步于"采集端可直读"：没有抓取方配置、没有告警通道，也没有可分发的部署形态——
验证环境只能靠手工起 `specflow web`。对齐矩阵里 #42（观测后端）与 #44（部署形态）
因此长期为 0。

## 决策

1. **部署形态 = Dockerfile + 单机 docker compose，四个服务**：
   `web`（本镜像，`specflow web --host 0.0.0.0 --allow-remote`）、`prometheus`（抓取
   `/metrics` + 评估告警规则）、`alertmanager`（分发）、`alert-receiver`（零依赖演示
   webhook 接收器，落 JSONL）。**不做 K8s**——目标形态是"一台机器一条命令真跑起来"，
   不是生产编排；宣称了编排能力而没有真实集群使用经验，就是造假。
2. **抓取鉴权走现有令牌体系，不开匿名口子**：`/metrics` 受访问令牌保护（审计 P1-16），
   `specflow web` 新增 `--token` 固定令牌（默认仍是随机令牌），Prometheus 以 query
   参数带同一令牌。演示档令牌 `specflow-demo-token` 在 compose 与 prometheus.yml
   两处同步出现，正式部署必须改。**拒绝**"给 Prometheus 单独开无鉴权 metrics 端点"
   的做法——指标暴露阶段名与运行节奏，不适合匿名可读。
3. **告警规则只引用真实存在的指标**：`specflow_stage_runs_total{stage,result}` 来自
   事件流聚合（`render_event_metrics`），规则三条：阶段失败、门控等待人工、主链路
   停摆（`absent` + 24h，空仓库不误报）。演示通道是 webhook → JSONL；真实通道
   （企业微信/飞书/Slack）换 alertmanager.yml 的 url 即可，链路结构不变。
4. **告警接收器零依赖**：stdlib `http.server`，不做业务处理——它的价值是让
   "告警通道"这条链路本机可真实走通并留下可查证据（`deploy/data/alerts.jsonl`）。

## 验证边界（如实记录）

- 本机 Docker daemon 当前不可用（Docker Desktop 安装不完整、WSL distro 停止），
  "镜像可起"在本仓以三层证据代替：①`docker compose config` schema 校验通过；
  ②compose/Dockerfile/告警接线的结构断言单测（`tests/unit/test_b2_deploy.py`）；
  ③告警接收器真实进程冒烟（webhook POST → JSONL 落盘）。daemon 可用的环境执行
  `docker compose up -d --build` 即为第四层。
- `prometheus.yml` 内不做环境变量替换（Prometheus 不支持该语法），令牌同步靠注释
  约束，不靠魔法。

## 后果

- +`Dockerfile`、`docker-compose.yml`、`deploy/{prometheus,alerts,alertmanager}.yml`、
  `deploy/alert-receiver.py`；`specflow web` 增加 `--token`。
- 矩阵 #42、#44 补齐；B2（覆盖率门槛 75 + 告警 + 容器镜像）整体收口。
- K8s/Helm/自动扩缩容明确不在范围内，后续需要时另立 ADR。
