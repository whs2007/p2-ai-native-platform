# AI-Native 全流程平台（Spec 驱动的 Agentic Software Engineering）

[![CI](https://github.com/whs2007/p2-ai-native-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/whs2007/p2-ai-native-platform/actions/workflows/ci.yml)
[![CodeQL](https://github.com/whs2007/p2-ai-native-platform/actions/workflows/codeql.yml/badge.svg)](https://github.com/whs2007/p2-ai-native-platform/actions/workflows/codeql.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](./LICENSE)

把「项目初始化 → 需求理解 → 技术设计 → 任务拆解 → TDD 实现 → QA 验证 → 归档沉淀」固化成**可执行、带人工门控、产物落盘**的 AI 研发流水线：9 条阶段命令、4 个 Hooks、一套产物契约，让 AI 只能按流程、按契约推进，而不是自由发挥。

AI 写代码不缺能力，缺的是**过程约束**：上下文每次会话重建、阶段靠人脑串联、产物散落在对话里、危险命令无人拦、踩过的坑不沉淀。本平台把流程变成**状态机 + 产物契约 + 门控**——阶段是状态（`.spec/state.json`），产物是阶段间唯一可信输入（`.spec/artifacts/*.md`），越级命令在门控层就被阻断。

> 全局架构见 [docs/07 详细设计与接口契约](./docs/07-详细设计与接口契约.md)。

- **运行时零第三方依赖**：Python 3.11+ / stdlib only，交互为 CLI 与本地 Web 控制台（图形 + 终端双模式）。
- **离线可跑**：默认 mock LLM + mock 平台，不需要网络与 API Key，`demo.py` 一键走完全流程。
- **四种平台档位**：`mock`（查表）/ `live`（12 端点 REST 契约）/ `local`（本机真跑 CI、真发 staging RPC）/ `oss`（真实 GitHub Actions · Issues · OAuth）；调用方 S1/S4/S6 不感知切换。
- **可插拔性可验证**：12 端点规范是单一事实源，`platform_conformance.py` 对任意网关做黑盒检查（16 项，不支持的能力记 SKIP 而非 PASS），见 [18 平台契约与接入指南](./docs/18-平台契约与接入指南.md)。
- **可选生产级属性**：`SPECFLOW_ENTERPRISE=1` 叠加 RBAC、防篡改审计链、弹性平台调用、CI 作业状态机。
- **并发写入有代数**：`state.json` 使用 `revision` + `expected` 的写入代数 CAS，锁内重读不一致即 `StateConflict`（exit 2）；自动写者（hook / 轮次计数）有界重试，人工命令一次尝试即报错，绝不静默覆盖。
- **成本在调用前硬闸**：唯一 LLM 出口外包 `CostGuard`，预算触顶时 exit 2 且**一次请求都不发**；未定价模型只记 token、不编造金额、不阻断。
- **数据生命周期可演练**：`specflow migrate` 先备份、失败回滚；`retention audit|purge|trash` 默认演练、确认后才软删除；`backup` 产出带 sha256 的整仓快照。
- **可嵌入**：`specflow` 作为 CLI 装进任意目标仓库，Hooks 由宿主（如 Claude Code）注册。
- **可度量、可演练**：零依赖指标内核（Prometheus 文本出口）+ SLO/错误预算 + 性能基线退化门禁 + 灾备演练脚本，见 [17 可观测性](./docs/17-可观测性与SLO.md)、[16 灾备演练](./docs/16-灾备与恢复演练.md)。
- **决策可追溯**：[31 篇 ADR](./docs/adr/README.md) 正典化关键取舍；[CI 五道默认门禁 + 两条可选档](./.github/workflows/ci.yml)（静态检查 / 文档一致性 / 3OS×2Py 测试矩阵 / 性能基线 / 部署冒烟，另有手动 OSS 联调与周度能力基线）守住「文档与实现不漂移」。

---

## 1. 安装

前置：Python ≥ 3.11、pip。mock 模式无需网络，也无需 `.env`。

```bash
git clone git@github.com:whs2007/p2-ai-native-platform.git
cd p2-ai-native-platform
pip install -e ".[dev]"          # 开发/仓库内推荐 editable；也支持 pip install .
```

`pip install -e` 会注册 `specflow` console script，Hooks 与宿主集成依赖它；仅运行纯 demo 可跳过。`skills/`、`templates/`、`hooks.json`、`web_static/` 随包分发；`fixtures/demo-repo` 仅仓库内的 demo 脚本使用。

验证安装：

```bash
python -m specflow doctor
python -m pytest -o addopts= -q
```

## 2. 快速开始（离线，零网络）

```bash
python scripts/demo.py --mode mock --reset
python scripts/demo.py --mode mock --reset --fixture pipeline-fail
```

`demo.py` 会在 `.demo/visit-import` 复制一份演示仓库（不污染 `fixtures/demo-repo`），依次执行：
`init → /project-init → /domain-input → /prd-input →（越级 /plan-task 被阻断）→ /explore → /tech-design → gate approve design → /plan-task → /add --task T1 → /qa-validate → /archive → gate approve agents-md → status --check → doctor`，最后演示 `git reset --hard` 被 PreToolUse deny。

加 `--fixture pipeline-fail` 时走失败分支：QA 报告 `verdict=fail` 并定位到 pipeline 段，随后 `/archive` 在门控层被 exit 2 阻断。

## 3. 运行档位

### 3.1 本地真实执行（`PLATFORM_MODE=local`）

```bash
python scripts/demo.py --mode mock --platform local --reset
python -m specflow auth issue --as lin.xu --role gate-approver
python -m specflow org --json
```

LLM 仍用 mock 保证确定性；平台侧换成真实动作：CI 真跑 `ast-parse` / `pytest` / 构建 sha256 清单，staging RPC 真发带 Bearer 令牌的 HTTP 请求并校验交付证据，身份由 HMAC 令牌验签得出。

- 证据落盘 `.spec/platform/pipeline-runs/<run_id>/{job.json,job.log,manifest.json}`、`.spec/platform/features/*.json`；组织知识库默认 `~/.specflow/org`（`SPECFLOW_ORG_DIR` 可改）。
- 可选 `SPECFLOW_GIT_BRANCH=1` 真创建/切换 feature 分支；`SPECFLOW_STRICT_GATES=1` 把 tdd/qa 抽检点升级为阻断人门。
- 图片 OCR 读取同名 `.ocr.txt` sidecar，不自带 OCR 引擎。

### 3.2 企业级配置档（`SPECFLOW_ENTERPRISE=1`）

```bash
python scripts/demo.py --mode mock --platform local --enterprise --reset
python -m specflow enterprise --json
python -m specflow audit --verify --json
python -m specflow auth rotate --as lin.xu
```

叠加生产级工程属性：审批前 RBAC 强制授权、全部敏感动作写防篡改 hash-chain 审计、平台调用带重试/熔断/幂等/软超时、CI 作业状态机、组织库 CAS 与溯源。

- 证据落盘 `.spec/audit/chain.jsonl`、`.spec/enterprise/{tokens.json,idempotency.json,jobs/}`。
- 不开启时行为与上一档完全一致；`SPECFLOW_AUDIT=1` 可只开审计，`SPECFLOW_ENTERPRISE_ROLE=viewer` 可演示权限收紧。
- 这是本地工程属性，不是接入真实企业内网。

### 3.3 接真实模型（`LLM_MODE=live`）

```bash
cp .env.example .env
# 编辑 .env：LLM_MODE=live / LLM_BASE_URL / LLM_MODEL / LLM_API_KEY
python -m specflow doctor          # 应显示 llm_mode=live, key=set
python scripts/demo.py --mode live --reset
```

- 使用 OpenAI 兼容 `/chat/completions`（`urllib` 直连），要求模型输出 JSON；内置 JSON 解析失败回填重试 1 次、HTTP/超时重试 1 次。
- 默认配置为阿里云百炼 `qwen-plus`。换模型/厂商只需改 `.env`，不改代码；不同模型对 JSON 输出稳定性有差异。
- 每次调用的 usage 写入 `.spec/traces/stage-*.jsonl`，可用 `python scripts/usage_report.py --project-dir .demo/visit-import` 核对。
- `LLM_CACHE=1` 可缓存真实响应用于回放（trace 标 `cached=true`）。
- 单阶段约 10–40s、全流程约 2–8min，不承诺固定时延；失败时按 `docs/07` §7 不落盘、可重试。

> `.env` 含 API Key，已在 `.gitignore` 中排除，请勿提交。

### 3.4 Web 控制台

```bash
python scripts/demo.py --mode mock --reset
python -m specflow web --project .demo/visit-import --open   # http://127.0.0.1:8030
```

图形界面展示 9 阶段流水线与门控状态、产物列表 + Markdown 阅读、Trace 事件、TDD Agent 逐轮事件、校验问题、门控一键批准/打回/修订、阶段命令执行（SSE 实时日志）；顶部可切换到内嵌终端模式（`status --json`、`doctor`、`run`、`gate approve`、`restore` 等）。默认只绑定 `127.0.0.1`，命令不经过 shell 且有白名单，产物读取有路径穿越防护。设计说明见 [docs/10-Web控制台](./docs/10-Web控制台.md)。

### 3.5 容器部署与告警通道（单机 compose 演示档）

```bash
docker compose up -d --build
#   Web 控制台   http://localhost:8030/?token=specflow-demo-token
#   Prometheus   http://localhost:9090   （targets 里 specflow/web 应为 UP）
#   Alertmanager http://localhost:9093
#   告警落地     deploy/data/alerts.jsonl
```

四个服务：`specflow web`（本仓库镜像）→ Prometheus 抓取 `/metrics`（带 `--token` 固定令牌，
不开放匿名读）→ Alertmanager 分发 → 演示 webhook 接收器落 JSONL。告警规则三条：
阶段失败 / 门控等待人工 / 主链路停摆（24h `absent`）。**演示令牌必须替换**；K8s 与高可用
不在范围内。设计说明见 [ADR-026](./docs/adr/026-部署形态单机compose与告警通道.md)，
可观测性全貌见 [docs/17](./docs/17-可观测性与SLO.md)。

### 3.6 HTTP 平台适配层（本地 stub 验证契约）

```bash
# 终端 A：启动本地 stub（返回 mock_data 预置数据）
python scripts/platform_stub.py --port 8765 --token dev-token

# 终端 B：让 CLI 走 HTTP 平台
export PLATFORM_MODE=live PLATFORM_BASE_URL=http://127.0.0.1:8765 PLATFORM_TOKEN=dev-token
python -m specflow doctor
python scripts/demo.py --mode mock --reset          # 全链路走 HTTP 平台，LLM 仍 mock
```

12 个端点的**唯一事实源**是 `specflow/platforms/contract.py::ENDPOINTS`，完整表与接入指南见 [docs/18](./docs/18-平台契约与接入指南.md)。4xx 立即失败，5xx/连接错误重试 1 次，错误统一 `PlatformError`（exit 1）。

```bash
python scripts/platform_conformance.py --self-test          # 起临时 stub，16 项黑盒检查
python scripts/platform_conformance.py --base-url http://127.0.0.1:8765 --token dev-token
```

`SPECFLOW_PLATFORM_PREFLIGHT=1` 可在构造平台时做只读预检，对端不合契约直接 fail-fast；`doctor` 本身永远不发网络请求。

### 3.7 真实开源组件（`PLATFORM_MODE=oss`）

```bash
# 凭证只从环境变量注入，详见 .env.example 与 docs/18 §5
export PLATFORM_MODE=oss
export SPECFLOW_OSS_GITHUB_TOKEN=<fine-grained PAT>
export SPECFLOW_OSS_GITHUB_REPO=owner/repo
export SPECFLOW_OSS_GITHUB_WORKFLOW=oss-smoke.yml
python -m specflow doctor
python scripts/oss_live_check.py --branch main --json
```

身份来自真实 GitHub OAuth token（`GET /user`），CI 由 `workflow_dispatch` 真触发并轮询真实 run，
文档 / feature 落在 GitHub Issues；OCR 在该档位**明确不支持**（适配器符合性报告如实记 `11 PASS / 1 SKIP`）。
本机测试一律指向 `127.0.0.1` 假服务，公网请求只发生在显式提供凭证的手动联调中。
**这不是接入真实企业内网**，边界见 [docs/18 §6](./docs/18-平台契约与接入指南.md)。

## 4. 主链路与机制

9 条阶段命令 = **2 个上下文初始化** + **7 个主链路阶段**：
`/project-init` → `/domain-input` → `/prd-input` → `/explore` → `/tech-design` →（`gate approve design`）→ `/plan-task` → `/add` → `/qa-validate` → `/archive` →（`gate approve agents-md`）。

| 机制 | 实现 |
|---|---|
| 阶段状态机 | `skills/*/SKILL.md` 是唯一事实源；`engine/stages.py` 解析为 `Stage`；`.spec/state.json` 记录阶段/门控/轮次 |
| 机器门 + 人门 | `engine/gate.py` 纯函数：缺产物 / 状态不符 / hash 篡改直接 block（exit 2）；连续 3 次失败转人工（exit 3） |
| 产物契约 | front-matter + 正文章节 + 结构化 JSON 附录，`artifacts/schema.py` 强校验；覆盖写先备份，`approved` 产物 hash 锁定 |
| 4 个 Hooks | `specflow hook <Event>` 独立进程，stdin/stdout JSON；SessionStart 注入基线、UserPromptSubmit 解析门控、PreToolUse 拦危险命令、PostToolUse 追踪产物与索引 |
| 规则引擎 | W 白名单短路 → D 危险 deny（带替代方案）→ A 确认 → C 写入范围 |
| 多角色 TDD | Planner ≤8 步 → TestWriter 先写测试 → Executor 仅改声明文件 → Verifier 真跑 pytest；失败回流 ≤3 轮 |
| 平台适配 | docs-shuttle / Feature / pipeline / rpc / SSO 五件套，统一 `PlatformAdapter` 接口 |
| 规则回灌 | `/archive` 产出候选规则 → `gate approve agents-md` → 写回 `AGENTS.md` → 下次 SessionStart 生效 |
| 可观测 | 每次 hook 一行 JSONL（`.spec/traces/hooks-*.jsonl`），每次阶段一份 stage trace |

S5 内部是 Planner → Test Writer → Executor → Verifier 的 TDD 闭环；`/archive` 把新规则写回 `AGENTS.md`，形成「越用越准」的闭环。

## 5. CLI 命令

| 命令 | 说明 |
|---|---|
| `specflow init [--force] [--target PATH]` | 安装 `.spec/` 骨架、`hooks.json`、`AGENTS.md` 初版 |
| `specflow run "/<阶段命令> [参数]"` | 执行阶段（门控 → 执行 → 落产物 → 推进状态） |
| `specflow status [--check] [--json]` | 9 阶段 / 门控 / 产物表格；`--check` 校验字段与 hash |
| `specflow gate approve\|reject\|supersede\|revise <name> --as USER [--note]` | 人工门控；`agents-md` 触发规则回灌 |
| `specflow hook <SessionStart\|UserPromptSubmit\|PreToolUse\|PostToolUse>` | Hook 协议入口（宿主调用） |
| `specflow doctor [--json]` | 环境/配置自检 |
| `specflow restore <name> [--version N]` | 从备份回滚产物 |
| `specflow rewind <stage> [--reason TEXT] [--dry-run]` | 阶段级回退：下游产物降级 draft、人门重置、state 回退并写审计 |
| `specflow unlock <name> [--force]` | 清理残留写锁 |
| `specflow auth issue [--as USER] [--role ROLE] [--ttl N]` | 签发 HMAC 身份令牌（企业级档带 kid/jti） |
| `specflow auth revoke --jti ID [--reason]` | 撤销身份令牌（撤销后审批一律拒绝） |
| `specflow auth rotate [--as USER]` | 轮换签名密钥，旧密钥保留用于验签 |
| `specflow auth oidc ...` | OIDC device flow 本地等价入口（配置见 `doctor`） |
| `specflow org [--json]` | 查看组织知识库：已验证规则 / 来源项目 / 待审冲突 |
| `specflow audit [--verify] [--tail N] [--json]` | 校验防篡改审计链；链损坏返回 exit 2 |
| `specflow clarify [--check] [--strict] [--require-answered] [--answers-file F] [--json]` | 需求澄清门禁：规则式检出 PRD 模糊点，`--check` 只读 |
| `specflow provenance list\|show <artifact>\|verify <artifact> [--version N] [--strict]\|audit [--strict]\|rotate-key [--json]` | 代码级溯源：签名 / 产物 hash / 历史链校验，合法删除记 `purged` 不判红 |
| `specflow enterprise [--json]` | 企业级配置档快照：RBAC / 密钥 / 熔断 / 幂等 / 作业 / 审计 |
| `specflow metrics [--format prometheus\|json]` | 可观测性出口：指标快照（Prometheus 文本 / JSON） |
| `specflow slo [--days N] [--json] [--fail-on-miss]` | SLO 达成率与错误预算燃尽率（`--fail-on-miss` 供 CI 阻断） |
| `specflow migrate [--check\|--dry-run\|--to N\|--json]` | `.spec/` 数据结构版本盘点与可回滚迁移（exit 2 待迁移 / 3 需人工） |
| `specflow cost status [--json] [--fail-on-budget]` | 成本状态：今日/本月花费、预算余量、未定价调用 |
| `specflow cost report [--by tenant\|project\|stage\|model\|day] [--days N]` | 按维度聚合花费（金额降序，标注未定价） |
| `specflow cost pricing [--write-example] [--force]` | 查看价格表或写出模板（不预填价格） |
| `specflow retention audit [--json] [--fail-on-expired]` | 保留期盘点：哪些产物已过期（只读） |
| `specflow retention purge [--name X] [--confirm] [--reason TEXT]` | 把过期/指定产物移入回收站（默认只演练） |
| `specflow retention trash [--empty] [--older-than N] [--confirm] [--shred]` | 查看回收站；到期批次可覆写删除 |
| `specflow backup [--out DIR] [--keep N] [--include-traces] [--list] [--json]` | 整仓快照：`.spec` → zip（sha256 + 轮转，供 cron/CI） |

验收/演练脚本（不是 CLI 命令，但都带可判定的退出码）：

| 脚本 | 用途 |
|---|---|
| `python scripts/deploy_smoke.py [--mode local\|compose] [--json]` | 部署冒烟：起服务 → 探针 → 401 守卫 → 杀进程 → 重启 → 再就绪 |
| `python scripts/bench_state_concurrency.py [--mode cas\|naive] [--workers N] [--writes M]` | 状态并发基准：`cas` 有丢失即 exit 1；`naive` 复现旧实现的丢更新 |
| `python scripts/check_docs.py [--release]` | 文档死链 / ADR 索引 / 版本一致性门禁（CI 门禁 2） |
| `python scripts/agent_eval.py [--k N] [--strict]` | Agent 能力基线重评：对比 `evals/agent_baseline.json`，漂移即红 |
| `python scripts/analyze.py` | 一致性分析：M1–M3 输入缺失判失败，C4/C5 规则检覆盖与孤儿报告 |
| `python scripts/platform_conformance.py --self-test` | 12 端点黑盒符合性：16 项检查，不支持的能力记 SKIP 而非 PASS |
| `python scripts/verify_offline.py`、`python scripts/verify_clean_checkout.py` | 断网验证与干净检出验证，避免「本机有缓存所以通过」 |

9 条阶段命令：`/project-init`、`/domain-input`、`/prd-input`、`/explore`、`/tech-design`、`/plan-task`、`/add`、`/qa-validate`、`/archive`。

退出码：`0` 成功 · `2` 门控/规则硬阻断 · `3` 需人工 · `1` 运行错误。

### 5.1 验证与判据（可复跑）

| 判据 | 命令 | 本机结果 |
|---|---|---|
| 全量测试 | `CODEBUDDY_SAFE_DELETE_ENABLED=0 python -m pytest -q` | **1012 collected / 1006 passed / 6 skipped**（跳过项需 Docker daemon 或外部真服务，脚本明确记 skipped，不冒充通过） |
| 静态门禁 | `python -m ruff check . && python -m ruff format --check . && python -m mypy` | 全部 0 问题；CI 另跑 bandit 与文档一致性 |
| 并发正确性 | `python scripts/bench_state_concurrency.py --mode naive --workers 6 --writes 10`（再换 `cas`） | naive **12/60**（丢 80% 且零报错）→ cas **60/60**；10×50 加压 **500/500**；成本闸失败路径 **60/60** |
| 部署可恢复 | `python scripts/deploy_smoke.py --mode local --json` | 起服务 → `/healthz` → `/readyz` → 401 守卫 → 杀进程 → 重启 → 再就绪，全通过；compose 档无 daemon 时明确 skipped |
| 变异验证 | 拆 CAS / 闸改事后 / 探针挪鉴权后 / 版本回退 / 重试置 0 / 拆线程锁 | 对应 **6 / 3 / 4 / 1 / 2 / 0** 条用例转红；最后一项说明线程锁在当前文件中不是独立判据 |

> 这些数字不是一次性截图：`bench_state_concurrency.py`、变异用例和 `deploy_smoke.py` 都留在仓库里，可逐条重跑。静态检查里的 `CODEBUDDY_SAFE_DELETE_ENABLED=0` 只用于绕开宿主沙箱的批量删除垫片（CI/Linux 不需要）。

## 6. 目录结构

```text
p2-ai-native-platform/
├─ README.md                  # 本文件
├─ pyproject.toml             # 零运行时依赖；console_scripts: specflow
├─ .env.example / hooks.json  # live 模型配置模板；宿主 hooks 注册
├─ docs/                      # 项目文档：01-05、07-11、16-17 + adr/
│  └─ adr/                    # 31 篇架构决策记录（背景 / 取舍 / 替代方案 / 验证方式）
├─ assets/                    # 本地素材（不入库）
├─ specflow/                  # 主包（stdlib only）
│  ├─ cli.py config.py errors.py util.py jsonschema.py output_schemas.py doctor.py
│  ├─ migrations.py            # schema 版本契约、迁移链求解、先备份失败回滚
│  ├─ costs.py                 # 调用前 CostGuard + 账本 + 租户维度报表
│  ├─ retention.py             # 保留期盘点 / 软删除 / 回收站 / 到期 shred
│  ├─ backup.py                # .spec 整仓 zip 快照 + sha256 + 轮转
│  ├─ clarify.py / analyze.py  # 澄清门禁与一致性分析（C4/C5 规则）
│  ├─ provenance.py            # 产物↔调用签名、历史链、密钥轮换
│  ├─ observability.py        # 指标内核（Counter/Gauge/Histogram）+ 结构化日志
│  ├─ slo.py                  # SLO 达成率与错误预算燃尽率
│  ├─ engine/                 # stages(解析 SKILL) / state(revision+CAS) / gate / runner(9 阶段) / actions / status
│  ├─ backends/               # StateBackend 协议 + FileBackend（锁内重读 CAS）
│  ├─ artifacts/              # frontmatter / store / schema / indexer / lock / feedback
│  ├─ hooks/                  # protocol / manager / rules / 4 个 handler
│  ├─ llm/                    # base / openai_compat(urllib) / mock / mock_data
│  ├─ agents/                 # planner / test_writer / executor / verifier / loop / static_check
│  ├─ platforms/              # base / mock / http / local / oss（本地真实执行与开源组件）
│  ├─ skills/<slug>/SKILL.md  # 9 个阶段契约（随包分发）
│  ├─ templates/              # 7 份产物模板（含 test_unit.py）
│  ├─ enterprise/             # audit / rbac / resilience / jobs / runtime / context
│  ├─ auth.py / oidc.py       # HMAC 身份令牌（kid/jti 轮换）与 OIDC 设备流
│  └─ org_knowledge.py        # 组织级知识库（CAS / provenance / 撤回 / bundle）
├─ benchmarks/                # 性能基线脚本 + baseline.json（p50 回归门禁）
├─ deploy/                    # compose / prometheus / alertmanager / 告警接收器
├─ evals/                     # agent_baseline.json（能力基线漂移尺子）
├─ .github/workflows/         # ci / codeql / release / oss-smoke
├─ fixtures/demo-repo/        # 离线演示仓库（visit-import：PRD/领域知识/既有测试）
├─ tests/                     # unit / contract / e2e
└─ scripts/                   # demo / dr_drill / deploy_smoke / bench_state_concurrency / check_docs / agent_eval / analyze / platform_conformance / verify_offline / verify_clean_checkout / ...
```

运行时产物只写目标仓库：`.spec/{state.json,artifacts,index,traces,backup,locks}` + 仓库根 `AGENTS.md` / `domain.md` / `index.md` / `templates/`。

## 7. 项目文档

| # | 文档 | 内容 |
|---|---|---|
| 01 | [需求与场景](./docs/01-需求与场景.md) | 痛点、角色、9 阶段用户故事、MVP 边界、指标、风险、术语 |
| 02 | [PRD](./docs/02-PRD.md) | 29 条功能（P0/P1）、阶段门控、TDD 循环、Hooks 需求、平台 mock、CLI 表、NFR |
| 03 | [技术方案](./docs/03-技术方案.md) | 选型、架构、目录、模块设计、状态机、时序、降级、测试策略 |
| 04 | [产物规范与 Hooks 契约](./docs/04-产物规范与Hooks契约.md) | AGENTS/domain 模板、产物字段、hook JSON 协议、退出码、门控表、锁 |
| 05 | [里程碑与验收](./docs/05-里程碑与验收.md) | 工期拆分、依赖图、AC-01…AC-22、手工步骤、自检清单 |
| 07 | [详细设计与接口契约](./docs/07-详细设计与接口契约.md) | ADR、数据模型、模块 API、退出码、执行器行为、交付映射（实现唯一基线） |
| 08 | [工程规范与开发环境](./docs/08-工程规范与开发环境.md) | 环境基线、零依赖策略、live 接入、代码/测试/Git 规范、调试、DoD |
| 09 | [测试计划与验收矩阵](./docs/09-测试计划与验收矩阵.md) | 测试分层、离线确定性、AC 矩阵、live 人工验收、已知缺口 |
| 10 | [Web 控制台](./docs/10-Web控制台.md) | 图形/终端双模式、阶段/门控/产物/Trace、TDD Agent 面板、API |
| 11 | [嵌入其他项目与 Claude Code 示例](./docs/11-嵌入其他项目与ClaudeCode示例.md) | 作为 CLI 嵌入目标仓库、Claude Code hooks 配置、全流程示例、边界 |
| 16 | [灾备与恢复演练](./docs/16-灾备与恢复演练.md) | 三类故障注入、RTO/RPO 口径、恢复手册、演练脚本用法与边界 |
| 17 | [可观测性与 SLO](./docs/17-可观测性与SLO.md) | 指标清单、trace/结构化日志、SLO 与错误预算、与 doctor 的分工 |
| 18 | [平台契约与接入指南](./docs/18-平台契约与接入指南.md) | 12 端点表、黑盒符合性验证、真实开源组件接入、不宣称项 |
| ADR | [架构决策记录](./docs/adr/README.md) | 31 篇决策：为什么零依赖、为什么两个阻断门、审计链怎么防篡改、平台集成为什么不伪装企业接入…… |

## 8. 已知限制

> **先划边界，再看限制**：下列四条是实现边界，用于区分「本机可验证的机制」与「已接入生产环境的平台」：
> 1. **企业五件套（docs-shuttle / Feature / CI/CD / RPC / SSO）没有一项接入真实企业系统**——四档实现都是本地等价或契约适配，真实联调需要企业凭证。
> 2. **Hooks 不是主控调度器**：硬门控在 `specflow run` 引擎里，宿主 Hook 是可选增强、降级态 `gate=skip` 不参与门控。
> 3. **"沙箱"是文本级规则**：正则 + 路径判断，防手滑不防绕过；容器隔离档只有 compose 形状测试，隔离效果未实跑。
> 4. **"可回滚"只覆盖我方产物与阶段**：外部副作用（CI 作业、RPC 请求、git 分支、组织库写入）不在回滚范围内。

- **live 只实测过 `qwen-plus`**：换 DeepSeek / 其它 Qwen 型号需按 [docs/08](./docs/08-工程规范与开发环境.md) 重跑一次；不同模型对 JSON 输出稳定性有差异。
- **平台未接真实企业内网**：`mock`（查表）、`live`（REST + Bearer 契约）、`local`（本机真实执行）、`oss`（真实 GitHub Actions / Issues / OAuth）都不等于真实 docs-shuttle / 企业 CI/CD / SSO 网关。`oss` 的身份是 GitHub OAuth token，不是企业 IdP；真实联调需显式 PAT，本机测试全程 127.0.0.1。见 [docs/18 §6](./docs/18-平台契约与接入指南.md)。
- **宿主 Hooks 是可选增强**：没有宿主时用 `specflow run` 走同一套引擎（门控/产物/状态一致），只是少了自动注入与自动阻断；协议由 `scripts/hooks_integration_smoke.py` 自动化冒烟，未在真实宿主会话里做长稳回归。
- **降级态不判门控**：`SKILL.md` 解析失败时 hooks 只做展示并 `gate=skip`（原因写入 meta），硬门控走 `specflow run`；内置降级表与契约的一致性由 `doctor → stage_defs_consistency` 锁定，但双事实源未彻底消除。
- **OCR 与静态检查边界**：`local` 的 `docs_ocr` 走三级可插拔链——同名 `.ocr.txt` sidecar 优先 → 配置 `SPECFLOW_OCR_CMD` 时调用外部 OCR CLI（如 tesseract）→ 两者都没有则明确 `unsupported`，不猜、不编文本；不内置图像模型（零运行时依赖约束）。`oss` 档位没有等价能力，直接报 `unsupported`；`agents/static_check.py` 只做 AST 语法与高风险调用检测，不等价完整 ruff/mypy。
- **组织知识库默认关闭**：避免未经显式同意写用户主目录；`SPECFLOW_ORG_ENABLED=1` / `SPECFLOW_ORG_DIR` / `PLATFORM_MODE=local` 任一可开启。
- **并发写是「单机 CAS」，不是分布式锁**：`state.json` 的写入从"原子替换"升级为**写入代数 CAS**（`revision`，锁内重读比对，不一致就 `StateConflict` 退出 2，而不是覆盖）。实测（可复跑：`python scripts/bench_state_concurrency.py --mode naive|cas --workers 6 --writes 10`）：6 进程 × 10 次写，旧实现只留下 12/60（**丢 80%，且零报错**），新实现 60/60、检出 68 次冲突并全部重试成功。**冲突的应对按调用者分两种**：`save()` 一次尝试就报错（人触发的命令，重跑是人的动作）；`bump_round` / `record_*` 等便利方法内置有界重试（hook 是自动写者，没人替它重跑）。**边界**：锁是文件锁，只在本机成立；跨机协作仍靠 Git，冲突仍靠人裁决，仍不做多人权限体系与分支冲突自动合并。产物写锁（`O_CREAT|O_EXCL`）、组织库 CAS 各自独立，未统一到同一条事务里。
- **"换存储"是留了口子但没做**：`StateBackend` 协议（`read` / `write` CAS）已抽出，`FileBackend` 是当前唯一实现；换 SQL/对象存储要自己实现并补并发用例，不是改个配置就能多机部署。
- **企业级配置档边界**：RBAC 是本地策略、幂等是调用级、软超时不强杀子进程、审计链能检测篡改但不能阻止有写权限的人整体重建。
- **代码级溯源是本地签名**：`.spec/platform/provenance.key`（0600）签发，记录带 `key_id`；`specflow provenance rotate-key` 轮换并把旧钥归档到 `provenance-keys/<kid>.key`（历史记录继续可验），跨机验签需分发归档钥。检测篡改不阻止有写权限者连同密钥重建，不等价 KMS/HSM；关联到产物版本，不做到代码行。
- **成本闸是本地账本**：`.spec/metrics/cost-*.jsonl` 追加记账，预算在**调用前**判定（超限 exit 2、一次请求都不发）；但价格表要人工填（`specflow cost pricing --write-example`，**故意不预填数字**），未定价的模型只记 token 不记金额、**不阻断**——所以"没配价格表就等于没有预算"。预算累计是单进程内存缓存 + 落盘对账，多进程并发时可能各自少算一小部分；不等价企业计费系统（无配额中心、无分摊结算、无发票口径）。
- **保留期是软删除，不是加密**：`retention purge` 把产物与**版本备份**一起移到 `.spec/trash/<批次>/` 并写 manifest，到期用 `trash --empty --shred` 覆写删除；产物被删后 `provenance` 报 `purged` 而不是判红（合法删除 ≠ 篡改）。**不做应用层静态加密**——产物是给人看的 Markdown，被 git/编辑器/审阅工具直接读取，应用层加密会让这些全部失效；真正的静态加密属于磁盘/对象存储层（LUKS、S3 SSE）。也不做字段级脱敏（规则依赖业务，无法通用）。
- **部署可验证到什么程度**：`/healthz`（存活，不查依赖）与 `/readyz`（就绪，查 .spec/状态/静态资源）已用真实 HTTP 实测，`scripts/deploy_smoke.py --mode local` 覆盖"起→探针→杀进程→重启→再就绪"；compose 已加 healthcheck/资源上限/日志轮转，**但容器隔离档在本机仍无 Docker daemon，实测为 `skipped`**（脚本会明说没跑，不冒充通过）。定时能力靠 `specflow backup` + 外部 cron/CI 调度，项目不自带守护进程。
- **指标口径**：产物齐全率、门控拦截、注入 token 预算、TDD 轮次可测；无对照实验，不声称「效率提升 xx%」。

## 9. 许可

MIT，见 [LICENSE](./LICENSE)。
