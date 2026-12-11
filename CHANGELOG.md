# Changelog

本文件记录 specflow 的可发布变更。格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循语义化版本。**验证数据与过程汇报不放这里，也不放 README**。

## [Unreleased]

### 新增

- **并发写冲突检测（M1 · 服务端化第一刀）**：`state.json` 的写入从"原子替换"升级为**写入代数 CAS**。
  新增 `specflow/engine/backend.py`（`StateBackend` 协议 + `FileBackend`）：`save()` 在跨进程文件锁内
  重读盘上 `revision`，与我方基于的版本比对，不一致抛 `StateConflict`（退出码 2）而不是覆盖；一致则写并 +1。
  同进程并发用线程锁、跨进程用文件锁，两层顺序固定不互等。
  `State` 增 `revision` 字段（`schema_version` 2→3，迁移只补一个 0，**价值在版本号表达的语义**：
  不升版本，老数据没有 `revision`，两个写者的 `expected` 都是 0，冲突检测会被静默绕过）。
  `specflow status` 输出 `rev N`，冲突时可核对盘上代数。
- **并发缺陷两处修复（Windows 特有）**：① `FileLock.release()` 遇"锁文件正被读"会静默失败，
  锁残留到 TTL 导致别人干等（实测 6 进程 × 10 次写从 1s 退化成 180s 超时）；改为带重试并留事件
  `lock.release_failed`。② `os.open(O_CREAT|O_EXCL)` 在"文件正在被删"时返回 `PermissionError`
  而非 `FileExistsError`，原来会直接把命令打崩；现按"锁可能已存在"重新判断，必要时重试创建。
- **读侧抗 `os.replace` 竞争**：`util.read_text_retry` 公开化（`load_json` 一直在用，新代码重写读逻辑时漏过），
  `FileBackend.read()` 改走它——Windows 上 replace 的瞬间读者会拿到 `PermissionError`。

- **状态冲突在存储层收敛（有界重试 + 退避）**：`StateStore` 的变更类方法（`advance` /
  `record_artifact` / `record_gate` / `bump_round` / `record_gate_failure` …）遇到 `StateConflict`
  时**自己重读重试**（默认 8 次、指数退避封顶 0.2s + 抖动），不再把冲突甩给调用方。理由是自动写者不会被
  人重跑：hook 触发门控失败计数时，一次冲突在业务上就等于「这次计数真的丢了」——检测越准丢得越准。
  超过次数上限仍抛 `StateConflict`（有人长时间占着状态，该让人来看）。
- **并发基准脚本**：新增 `scripts/bench_state_concurrency.py`——同一份 `state.json` 上跑
  `--mode naive`（读-改-写、无锁无校验，即批次 E 之前的实现）与 `--mode cas`（锁内版本比对），
  输出丢失数 / 冲突数 / 吞吐 / p50-p99 延迟，`cas` 有丢失即退出码 1（M5 机器判据）。
  把"旧实现丢 75%"从一次性手测变成可复跑实验。
- **版本号一致性护栏**：`tests/unit/test_version_consistency.py` 断言包内 `__version__` /
  `pyproject.toml` / `CHANGELOG` 最新发布标题三处一致，并验证 `specflow --version` 的输出。
- **成本硬闸与租户计量（M2）**：新增 `specflow/costs.py` —— 在唯一的 LLM 出口 `get_llm()` 外包一层
  `CostGuard`，每次调用**前**用「账本累计 + 本次预估」判定日/月预算，超限抛 `BudgetExceeded`
  （退出码 2，**一次请求都不发**），调用后按真实 usage 落 `.spec/metrics/cost-<date>.jsonl`。
  价格表外置 `.spec/pricing.json`（`unit` 支持 `per_1k_tokens` / `per_1m_tokens`，模型名支持前缀匹配与 `*` 通配）；
  新增 `specflow cost status|report|pricing`（`--json`、`report --by tenant|project|stage|model|day`、
  `pricing --write-example` 写出模板）；`doctor` 增 `cost_budget` 检查组。
  租户/项目/阶段用 ContextVar 传递（`bind_cost_context` / `set_cost_context`），不改编 `LLMClient` 协议。
- **部署可运行性（M4）**：Web 增 `/healthz`（存活，**刻意不查依赖**——磁盘抖动时重启进程
  只会把可恢复故障放大成重启风暴）与 `/readyz`（就绪，查 spec 目录 / 状态可载入 / 静态资源，
  不就绪返回 503 摘流量）；两者**免鉴权且置于鉴权之前**（编排器探针不会带业务令牌）。
  `docker-compose.yml` 的 web 服务补 healthcheck / `stop_grace_period` / 资源上限 / 日志轮转。
  新增 `scripts/deploy_smoke.py`：`--mode local` 真起进程验证「起→探针→401 守卫→杀进程→重启→再就绪」，
  `--mode compose` 无 Docker 时明确报 `skipped`（不伪装通过）；CI 增 `deploy-smoke` job。
- **整仓快照备份**：新增 `specflow/backup.py` 与 `specflow backup`——`.spec` 打包为 zip
  （临时文件 + 原子替换，杜绝半截包）、计算 sha256、默认跳过 `traces` 与**自身输出目录**
  （否则第 N 次备份会把前 N-1 份装进去，体积指数膨胀）、`--keep N` 轮转。
- **数据生命周期（M3）**：新增 `specflow/retention.py` 与 `specflow retention audit|purge|trash` ——
  保留期策略（`.spec/retention.json`：`default_days` + glob `overrides`，`0` 表示永不回收）、只读盘点、
  **默认演练**的软删除（`--confirm` 才动文件）把产物**连同版本备份**移到 `.spec/trash/<批次>/`，
  manifest 记操作人/原因；到期 `trash --empty --shred` 先 0 覆写再删。删除同时清 `state`/索引条目。
- **删除 ≠ 篡改**：purge 写 `<artifact>.purged.json` 标记，`provenance verify` 结论变为 `purged=True`
  且保持 PASS（附加 warning），`provenance audit` 汇总新增 `purged` 计数——否则合法删除会让 CI 变红。
- **成本口径为"不编造价格"**：价格表默认不含任何数字，未定价的模型只记 token、金额记 0、
  **只告警不阻断**（缺配置就停摆等于用合规换可用）；模板 `pricing --write-example` 也不预填参考价。
- **数据版本契约与可逆迁移（M1）**：`state.json` / `index/artifacts.json` 的 `schema_version`
  从"标记位"变成真契约——新增 `specflow/migrations.py`（迁移注册表 + `plan()` 链路求解）与
  `specflow migrate [--check|--dry-run|--to N|--json]`：先备份到 `.spec/backup/migrate-<ts>/`、
  写失败自动回滚、已最新时完全 no-op。`1→2` 迁移做产物记录规范化（hash 小写、补 `stage`、
  补 `updated_at`）。`doctor` 增 `schema_version` 检查组。
- **溯源企业级能力（E1 v2）**：记录绑定 `artifact_version` / `stage` / `key_id`；同一产物的每次绑定
  追加到 `provenance/<artifact>.events.jsonl` 并用 `prev` 串成哈希链（检测历史被删改）；
  新增 `provenance audit`（批量核对，CI 用）与 `provenance rotate-key`（旧钥归档，历史仍可验签）。
- **澄清门禁可执行化（E2 v2）**：`STRICT_GATES=1` 时 `/tech-design` 前置检查会因「存在未答复澄清」阻断；
  CLI 新增 `--check`（只读）、`--require-answered`、`--answers-file`。
- **一致性分析补规则（E3 v2）**：M1–M3 输入缺失直接判失败；新增 C4（order 覆盖）与 C5（孤儿 TDD 报告）；
  findings 带 error/warning 与修复建议；非 specflow 仓库返回退出码 3。
- **能力基线漂移检测（E4/E9 v2）**：`scripts/agent_eval.py` 对比 `evals/agent_baseline.json`，
  报告 regression/improvement/new/removed；报告带 schema/harness/git sha/python/mode 元数据；
  TDD 用例改为一次跑两轮并断言修复确实发生；周度 CI 改为 `--strict`，漂移即红。

### 变更（需注意）

- **数据版本升到 v3，需要跑一次 `specflow migrate`**：`State` 增加 `revision`（写入代数）+ `schema_version` 2→3。
  老仓库仍可正常读写（缺字段按 0 处理），但 `migrate --check` / `doctor` 会提示待迁移；
  迁移只补 `revision: 0` 与版本号，**无破坏性改写**，且先备份到 `.spec/backup/migrate-<ts>/`。
- **`StateStore.save()` 现在可能抛 `StateConflict`**：以前"后写者静默覆盖先写者"，现在会拒绝。
  调用方正确写法是「冲突 → `load()` 重读 → 改 → 再 `save()`」。`init --force` 走 `force=True` 跳过校验。
  便利方法（`bump_round` 等）已内置重试，`save()` 仍是"一次尝试 + 明确报错"，两种语义按用途分开。
- **`get_llm()` 的返回值多了一层包装**：现在返回 `CostGuard`（内层才是 `OpenAICompatClient` /
  `MockLLM`）。按协议调用 `complete()` 的代码不受影响；若有人做 `isinstance` 判定或直接读客户端私有属性，
  需改用 `.inner`。`SPECFLOW_COST=0` 可退回裸客户端；测试注入的替身（`set_llm_for_tests`）不包装。

### 修复

- **`retention trash --empty` 在拒绝 `rmdir` 的宿主里留下空批次**：Windows 沙箱/垫片允许删文件但拒绝删目录时，
  `shutil.rmtree(ignore_errors=True)` 只清掉文件，空批次仍被 `trash` 列出来（3 条用例红）。
  改为逐层删文件与空目录；最后一步仍被拒就把空目录移到 `.spec/.trash-removed/`，回收站列表归零，且无残留可恢复内容。
- **`specflow --version` / `/healthz` 报旧版本**：`v3.4.1` 的 tag 与 `pyproject.toml` 都是 3.4.1，
  但包内 `__version__` 仍停在 3.4.0，对外报的是一个**看起来正确**的旧版本。已同步，并加一致性用例。
- **hook 兜底写会绕过 CAS**：`_bump_failure` 原先 `except Exception` 全兜，`StateConflict` 也落进
  「无锁直写」分支——在读-改-写窗口里可能盖掉别的进程刚写的改动，等于在冲突时刻自己把保护关掉。
  现改为：`StateConflict` 单独处理（留 `state.conflict_unresolved` 事件、本次不计数），不再直写。
- **`init` 写出的索引版本与状态不一致**：索引文件曾硬编码 `schema_version: 1`，导致刚初始化的
  仓库就显示"待迁移"。改为 `CURRENT_SCHEMA`。
- **版本盘点被聚合函数吞掉**：`detect()` 用 `min()` 求仓库版本，`state=99 / index=1` 会被判成 v1，
  把"数据比程序新"这个必须停的状态平均掉。改为先判超前（任一文件 > 当前即拒绝），再取最小值定迁移起点。
- **溯源验签会静默生成新密钥**：密钥缺失被误报成「签名不匹配」；改为验签 `create=False`，
  并区分「密钥缺失」与「记录被改」两种结论。
- **溯源签名字段集不一致**：`key_id` 在签名后才写入，导致所有记录验签失败。
- **`ok` 忽略版本/历史链 reasons**：历史被删仍显示 PASS。
- **`provenance --json` 放子命令前失效**：子解析器默认值覆盖父命令，改为 `argparse.SUPPRESS`。
- **clarify 章节检测假通过**：一句「暂无验收标准」曾可骗过检查，改为只认 Markdown 标题。
- **clarify 重跑覆盖人工答案**：改为合并已有 `answers`，内容不变时幂等跳过（不升版本）。
- **analyze 缺产物假绿**：缺失 design/tasks/tdd-report 时曾报「一致性通过」，现直接失败。
- **TDD eval 两轮断言相同**：等于没验证修复发生，改为两轮内容对比。

### 变更（需注意）

- `State()` 的 `schema_version` 默认值从 `1` 改为 `CURRENT_SCHEMA`（当前 2）：**新建**仓库即当前版本，
  不会再出现"刚 init 就待迁移"。v1 老仓库在首次使用前执行一次 `specflow migrate`（先备份，可回滚）。
- 读取遇 `schema_version > CURRENT_SCHEMA` 抛 `SchemaVersionError`（退出码 **3**，需人工决策），
  不再"尽力读取"——旧行为会在下次保存时把丢弃的字段写回，造成不可逆损失。

## [3.4.1] - 2026-12-07

### 新增

- **断网验证流程化（G7 收口）** `scripts/verify_offline.py`：
  此前「离线可跑」只有进程内 socket 打桩（e2e 主路径）+「演示前手工断网」两条腿。
  新脚本把网络守卫（拒绝非本机 `create_connection`/`getaddrinfo` 并记账）经
  `sitecustomize` 注入 demo 全流程的**每个子进程**——全流程跑完且零外部网络尝试
  才 PASS，本机回环放行以兼容 `--platform local`。一条命令：
  `python scripts/verify_offline.py`。守卫语义有单测（外联拒绝并记账、回环放行）。
- **demo.py 子进程依赖自检**：S5 的 TDD 回流在演示仓库里跑 `python -m pytest`，
  PATH 解释器没装 pytest 时整轮必败且误判 `needs_human`（报错只说「超过最大回流
  轮次」，极难定位）。`demo.py` / `verify_offline.py` 检测到仓库内 `.venv` 即把
  site-packages 注入子进程 `PYTHONPATH`，与 `pip install -e ".[dev]"` 环境对齐。

### 修复

- **Windows 断连被误记成 error 进审计** `web.Handler._sse`：
  客户端断开常抛 `ConnectionAbortedError`（Windows 形态），此前只接
  `BrokenPipeError`/`ConnectionResetError`，断连落进通用 except 被记成
  `outcome="error"`，且 except 里再发错误事件会对死连接二次抛错。
  改为统一接 `ConnectionError`，错误事件发送失败时放弃但不丢审计。
- **令牌不回显补上回归锁**：矩阵 #31「auth issue 打印 token」记的是声明保留，
  代码其实已默认不回显（落盘 0600 + 提示 `--show-token`），但这条行为没有测试保护。
  新增 `tests/unit/test_auth_issue_cli.py` 走真实 CLI，断言默认无明文、文件含 token、
  显式 flag 才回显。不改评分快照——只把已收敛的行为钉住，防止回退。
- **`/add --all` 一个任务挂掉会抹掉整批结果**：`_run_add` 只兜了 `GateBlocked`，
  LLM 429 / 网络错误 / 非遵从模型的 JSON 校验失败都会冒泡出循环——而报告是在循环
  之后才 `_save`，于是前一个任务白跑、后面的不跑、`tdd-report.md` 根本不落。
  修复：单任务异常转成 `<task-error>` 失败项 + `needs_human` outcome（TDD 循环层的
  `GateBlocked` 转失败项原则往外扩一层），报告照常落库、其余任务照跑。
  回归 `tests/e2e/test_add_all.py::test_add_all_isolates_a_failed_task`（ADR-031）。
- **来源标注被当正文回灌，组织库规则层层污染** `feedback.apply_rules` /
  `actions._added_rule_texts`：渲染层（索引、组织注入）往规则行尾拼的
  「（来源：…）」标注是给人看的，但候选原样回灌 §2、发布时又原样提取，
  导致组织库正文带着标注层层叠加（实测 `~/.specflow/org/rules.jsonl` 里
  同一规则有 1/2/3 层标注三个版本），且标注使文本不同 → 去重失效，
  跨项目复用一轮脏一轮。修复：候选写入前、发布提取前一律剥掉标注
  （`strip_source_annotations`），发布正文按 id 只认首处（§2 在前）。
- **组织知识库导出包的 `sha256` 校验不了文件** `OrgStore.export_bundle`：摘要算在
  「`sort_keys=True` 重建的一份序列化」上，而落盘的是 `indent=2`、未排序键、末尾带换行的
  字节 —— 两者处处不同，这个值永远对不上导出的文件本身，跨环境迁移时校验形同虚设。
  改为对落盘 payload 的字节取摘要。
- **组织库发布失败会留下发布锁** `OrgStore.publish`：只有 CAS 分支手动释放锁，
  写 `index.json` 失败 / 写项目快照失败 / 审计抛错都会把 `.publish.lock` 留在盘上，
  后续发布要白等 5 秒陈旧清理才能继续。改为把持锁主体抽到 `_publish_locked`，
  由 `publish` 的 `finally` 统一释放（`publish_commands` 一直是这么做的）。
- **流水线中途异常会让作业永远停在 `running`** `LocalPlatform.pipeline_trigger`：
  作业先 `queued → running`，一旦 `_run_pytest` / `_build_manifest` 等步骤抛异常，
  迁到终态的那段代码根本走不到，`job.json` 里只剩 `queued → running`，
  只能靠外部主动 `check_timeout` 兜底。改为把作业主体抽到 `_pipeline_steps`，
  异常时先 `_abort_job` 迁移到 `failed` 再上抛原始异常。
- **源码清单会静默吞掉不可读文件** `LocalPlatform._build_manifest`：
  `except OSError: continue` 让清单声称「这就是全部源码」而实际少了文件，
  审计据此判断产物完整性时会漏。改为记入 `unreadable` 字段
  （写进 `manifest.json`，并在流水线步骤 detail 里明示）。
- **组织库 JSONL 损坏行被无声跳过** `OrgStore._read_lines`：
  非法 JSON / 非 JSON 对象的行直接 `continue`，审计场景下「库里少了一条」
  与「本来就没有」无法区分。读取仍容错不中断，但日志留痕
  （文件名 + 行号），并在 `summary()` 新增 `corrupt_lines` 计数让调用方可见。
- **`org status` 信任派生缓存，损坏时报告假状态** `OrgStore.summary`：
  计数直接读 `index.json`，该文件损坏或陈旧时会显示「规则 0 条」而
  `rules.jsonl` 里明明有规则，无声兜底让零值冒充真实状态。改为计数一律从
  JSONL 源文件推导（index 只是缓存），损坏的 index 单独以 `index_corrupt`
  标记；`rule_count` 口径同时对齐 `rules()`（有效规则数，不含撤回记录）。
- **浏览器断开 SSE 后阶段命令仍在后台跑完** `web.run_stage_events`：
  `finally` 只关 stdout，子进程没有任何人收，会继续跑完并占着仓库锁与产物目录，
  而控制台已经显示「已断开」。改为只在**没读完** stdout 时 `kill` + `wait`，
  正常路径不动退出码。

## [3.4.0] - 2026-12-07

把「对齐原项目」从机制层推到**可复跑证据层**：双模等价与统一执行网关、多栈 TDD
（Python / Go / Node 三栈真跑收敛）、覆盖率门禁、单机编排与告警链路、企业档加固，
并补上 OCR 与 OIDC 两条平台真实化通道。所有结论都来自可重跑的命令，不写「应该能」。

### A1 · 双宿主事件归一与执行后端双模

把「这套东西到底是不是 Hooks 底座」这个问题变成可验证的两条路径，而不是靠文档声明。

- **宿主归一** `specflow/hosts/`：Claude Code 与 DeepSeek Harness 的事件/工具名归一到同一模型；
  未知宿主、未知工具名**不静默通过**（fail-closed）。取舍见 [ADR-022](./docs/adr/022-双宿主事件模型.md)。
- **执行后端双模** `specflow/backends/`：`inline`（进程内）与 `host`（交宿主执行）共享同一状态机与
  产物契约，`scripts/host_parity.py` 对两条路径做等价性对拍。
- **宿主预置** `scripts/host_e2e.py`：dsh 的 `.dsh/hooks.json` 信任指纹可程序化预置（sha256），
  不依赖手工点“信任”。
- 注入体积实测 `scripts/inject_report.py`（SessionStart / UserPromptSubmit 上限），
  危险命令样例 `scripts/policy_probe.py`。

### A2 · 执行边界：统一网关 + 多栈测试验证

- **`ExecutionGateway`**（`specflow/execution/gateway.py`）：所有子进程唯一入口 ——
  `check_command` 策略裁决 → 资源限制（超时 / 输出上限 / 环境净化）→ 可选容器（只读挂载 + 断网 + mem/cpu）。
  策略异常与无人值守下的 `confirm` 一律 fail-closed；能力边界仍只由 `hooks/rules.py` 裁决，不双实现。
- **多栈测试运行器**（`specflow/execution/runners.py`）：按仓库证据识别 `python` / `go` / `node`，
  无证据时明确 `unknown`（不支持，不猜）。
- **`Verifier` 多栈化**（`specflow/agents/verifier.py`）：不再把 `pytest` 写死。python 走 pytest 并保留
  `-o addopts=` / `-p no:cacheprovider` 两条历史细节；go 走 `go test -v ./...`（**必须 `-v`**，否则没有
  `--- PASS:` 行，用例数一个都数不出来）；node 走 `npm test`，读不到 TAP 计数就把 total 记 0 ——
  不编数字进 `tdd-report`。**工具链缺失（go/npm 不在 PATH）不是测试失败**，单独给出
  「本轮未执行任何测试，不判定为通过」。
- **Go 目标仓库样例** `fixtures/go-service`：最小可用 Go 项目（门店编号规范化 + 3 条真测试），
  作为多栈验证的真目标，而不是用假命令名糊过去。
- **证据脚本** `scripts/a2_evidence.py`：一次性给出四组结论 —— 破坏性命令在网关处被 deny 且文件确实未改动、
  四类仓库的栈识别、Go 真跑（通过 3/3 与失败用例名解析）、容器档可用性。
  容器档在本机**未验证**（Docker Desktop 需 WSL2，而 `wsl.exe` 被宿主安全策略禁止），报告中写
  `unverified` 并附原因，不把「命令形状正确」说成「隔离已生效」。取舍见
  [ADR-023](./docs/adr/023-执行边界统一网关与多栈验证.md)。

### A3 · 主链路深度：回退、影响面、最小改动、质量门槛

- **阶段级回退** `specflow rewind <stage>`（`specflow/engine/rewind.py`）：`state.stage` 退到目标阶段，
  目标及下游产物降级 `draft`、清 `approved_by`、人门重置 `pending`，写 `stage.rewind` 审计事件与阶段事件流。
  **不删文件**——历史必须可追，重做由状态机驱动而不是 `rm`。`--dry-run` 先看计划，`--json` 给自动化用。
- **设计门看影响面**（`specflow/artifacts/schema.py`）：`design.md` 必备章节增加「依赖面」「回滚面」，
  附录必填 `dependencies[{name,type,note}]` 与 `rollback{strategy,steps,verify}`；
  `strategy=none`、空 `steps`、缺 `verify` 直接判不通过，`gate approve design` 与 `status --check` 用同一套断言。
- **patch 式编辑**（`specflow/patch.py` + `Executor`）：`files[]` 支持 `{path, patch}` 打 unified diff，
  只改必要行；目标文件必须已存在、上下文必须逐行匹配、结果不得为空，任何一条不满足就 `GateBlocked`
  并给出期望/实际。**宁可失败不可猜**——错位的补丁比没打补丁危险。零第三方依赖。
- **覆盖率门槛**（`specflow/quality.py`）：`SPECFLOW_COVERAGE_MIN`（默认 0=关闭）开启后，python 栈带
  `--cov=<任务实现根>`，未达标判本轮失败并回注原因；`pytest-cov` 缺失记 `unsupported`，不伪造通过率。
  CI 同步加 `--cov-fail-under=70`（实测基线 72%，B2 后抬到 75）。取舍见
  [ADR-024](./docs/adr/024-主链路深度与质量门槛.md)。
- **修复：审计锁的"活人锁被偷"竞态**（`specflow/enterprise/audit.py`）。旧实现按墙钟 TTL（5s）判定
  锁过期即可抢占——慢文件系统（杀软实时扫描）下单次 emit 突破 5s，等待方把活人手里的锁当死锁
  抢走，两个写入者用同一份 head 算出相同 seq，审计链出现重复节点（实测复现 `[1,2,1,3,3,...]`）。
  现改为：**持有者进程已死才允许偷**（Windows 走 OpenProcess 探活），活进程到点也不偷、走既定
  contention 拒绝路径；`_release` 的 unlink 加重试（Windows 上与并发读句柄冲突会静默失败导致
  锁残留）。附带修复：`test_backends` 的 DSH 信任预置用例改用 `DSH_HOME` 隔离，不再写真实用户主目录。
- 未做：任务级并行（git worktree 隔离）仍为串行；worktree + 状态锁 + 合并冲突在 Windows/受限环境下
  不确定性过高，硬做只会得到一个"有时绿有时红"的并行器。

### B1 · 平台真实化：OCR adapter 与 OIDC 设备流

- **可插拔 OCR**（`specflow/platforms/ocr.py` + `docs_ocr`）：sidecar 优先 → `SPECFLOW_OCR_CMD`
  （JSON 数组模板，`{image}` 占位符）→ PATH 里的 tesseract/paddleocr → 都没有则 `unsupported`
  （`provider=none`+原因），**不伪造文本**。外部 OCR 子进程统一走 ExecutionGateway——策略 deny
  就是 failed，OCR 不是治理旁路；成功结果回写 sidecar 缓存，同一文档第二次解析离线可复跑。
  每张图片带 `provider` 字段，不把 sidecar 谎报成机器识别。
- **OIDC 设备授权流**（`specflow/oidc.py` + `auth oidc-login`）：RFC 8628 三步（设备码 → 轮询
  pending/slow_down/expired → userinfo），`github` 内置预设 + 标准 issuer discovery；拿到真实
  IdP 身份后映射 claims 签发本地 HMAC 令牌，RBAC/审计链零改动。**角色只发默认 [developer]**，
  审批权必须本地显式授予（与 A2-3 fail-closed 一致）；缺配置/IdP 不可达/过期分别给
  unsupported(退出 3)/failed(退出 4)，不落令牌、不伪造身份。
- 取舍见 [ADR-025](./docs/adr/025-平台真实化OCR适配器与OIDC设备流.md)。不做：内置 OCR 引擎
  （违背零依赖）、refresh token 持久化、OCR 版面分析。

### B2 · 工程化：覆盖率门槛 + 告警通道 + 容器镜像

- **覆盖率门槛抬至 75**：CI `--cov-fail-under=75`（实测基线 78%），跌破即红（矩阵 #41 收口）。
- **部署形态**（矩阵 #44，[ADR-026](./docs/adr/026-部署形态单机compose与告警通道.md)）：
  - `Dockerfile`（python:3.13-slim，零运行时依赖不变）+ `docker-compose.yml` 单机四服务：
    web / prometheus / alertmanager / alert-receiver，一条命令 `docker compose up -d --build`。
  - `specflow web` 新增 `--token` 固定令牌（默认仍随机），供 Prometheus 抓取 `/metrics`；
    不开匿名读——指标暴露阶段名与运行节奏。
  - 本机 Docker daemon 不可用，"镜像可起"以三层证据代替：compose config schema 校验、
    部署件结构断言单测、告警接收器真实进程冒烟（webhook→JSONL 落盘）。
- **告警通道**（矩阵 #42）：`deploy/prometheus.yml`（带令牌抓取）+ `deploy/alerts.yml`
  （三条规则：阶段失败 / 门控等待人工 / 主链路停摆 24h absent）+ `deploy/alertmanager.yml`
  → `deploy/alert-receiver.py`（零依赖演示 webhook 接收器，落 `deploy/data/alerts.jsonl`）；
  真实通道（企微/飞书/Slack）换 alertmanager url 即可。
- 取舍见 [ADR-026](./docs/adr/026-部署形态单机compose与告警通道.md)。不做：K8s/高可用、
  Push gateway / remote-write、告警去重之外的任何业务处理。

### B3 · 深度收口：画像依赖图 + 多栈命令基线 + 回灌扩展 + 注入预算实测

- **仓库画像**（矩阵 #1 收口，[ADR-027](./docs/adr/027-B3深度收口画像依赖图命令基线回灌与注入预算.md)）：
  扫描上限 200→1000（超限标 `truncated` 不静默）；`dep_graph`（Python ast 解析项目内
  import 边，Go/Node 目录近似边，外部依赖不入图）+ `call_edges`（顶层函数调用 → 定义
  文件，只建一层）；硬上限 400 节点/2000 边/400 调用边、单文件 200KB，画像永远有界。
- **命令基线多栈**（矩阵 #3 收口）：go.mod → `go vet/test/build`；package.json → 读
  `scripts` 真实 script 名；Cargo.toml → `cargo clippy/build`；Makefile → 解析目标优先
  `lint/check/test/build/ci`。按真实清单文件生成，不猜。
- **命令基线回灌**（矩阵 #6 收口）：`/archive` appendix 新增 `commands_proposed`
  （runner 从画像注入，不经 LLM）；approve agents-md 时 `apply_command_baseline` 整段
  刷新 AGENTS.md §4（快照语义），§4 缺失如实返回；组织库 `commands.jsonl` 每项目一条
  最新快照，与规则发布共用发布锁与 `org:publish` 权限。
- **注入预算实测**（矩阵 #14 收口）：修复 `inject_report.py` 临时仓库模式下报告随
  TemporaryDirectory 回收而消失的真实缺陷；实测 SessionStart 205 / UserPromptSubmit
  45 tokens ≤ 预算 900，报告匿名化入库 `docs/evidence/inject-report.json`。
- 验证：11 项 B3 单测（含 1000 文件画像不截断）全过；路线图 P0→A1→A2→A3→B1→B2→B3
  全部完成，估算总分达 91.25 目标线。

### A2 补口 · S5 多栈写入范围契约（Go fixture 走完 S5）

A2 当时把「Go fixture 走完 S5」标成「执行层达成 / 生成层待 live 模型」，复核后发现真正的
卡点不是模型，而是写入范围规则只认 Python：`plan_test.go` 在 C-02 就被判为实现文件拦下，
而 executor 的 C-03 又只拦 `test_*.py`，测试先行的约束在非 Python 栈上是空的。

- **跨语言测试文件识别**：`util.is_test_file()` 统一 `test_*.py` / `*_test.py` / `*_test.go` /
  `*.test.{js,jsx,ts,tsx,mjs,cjs}` / `*.spec.*`；agents 兜底与 `hooks/rules.check_write`
  收敛到同一判定（[ADR-028](./docs/adr/028-S5多栈写入范围契约.md)）。
- **mock 数据集按栈分表**：`stack_scenario()` 给 `tdd-plan/tdd-tests/tdd-impl` 加 `-go` 后缀，
  新增 `fixtures/go-s5` 与三张 Go 场景表；scenario 只被 mock 查表使用，live 客户端不读，
  对真实模型零影响。
- **可复现证据**：`tests/e2e/test_go_s5.py` 真跑 `go test`，两轮收敛（首轮布局串写错 →
  2 条失败回流 → 第二轮 3/3 全绿），并断言失败项用例名来自 `--- FAIL:` 原始输出；
  规则侧另有跨语言边界用例（Go/Node 命名各一条），无 go 工具链的机器 skip，不写假通过。
- **第三栈 Node**：`fixtures/node-s5` + `tdd-*-node` 三张表，`npm test` 走
  `node --test --test-reporter=tap`；`parse_generic_output` 新增 TAP `not ok N - <name>`
  用例名提取（失败项不再只有一句「退出码 1」）。`tests/e2e/test_node_s5.py` 两轮收敛
  （首轮空白串不报错 + 斜杠容错两个 bug → 2 条失败回流）。Windows 上 `npm.cmd` 需 shell
  而网关坚持 shell=False，该用例在 Windows skip 并记录为已知边界。
- **提示词不再是 pytest 专用**：`stack_payload()` 把 `stack.name / test_file /
  test_command / package / module_system` 注入 Agent 上下文，TestWriter / Executor 的
  系统提示词按栈选语言与命名。live 实测踩出的坑：只给命名惯例时模型自创 `package main`，
  与仓库既有 `package visitplan` 同目录冲突，编译三轮全红——**仓库事实要从仓库里读给模型**。
- **live 实测（生成层闭环）**：新增 `scripts/live_s5_probe.py`，qwen-plus 在 Go fixture 上
  一轮 3/3（32.15s），证据入库 `docs/evidence/live-s5-go.json`（含两次失败尝试的真实归因：
  package 名冲突、本机 go 缓存 Access denied）。不接 CI——CI 没有模型凭证。

### A2 补口续 · S5 既有契约上下文与拦截兜底（Python 大任务从 0/5 到 6/6）

live 实测把「模型会不会写代码」这个问题推进到「模型有没有拿到足够的事实」：

- **Python 同口径对照**：新增 `fixtures/python-s5`（单函数 3 条验收，与 go/node 同规模），
  `--lang python` 默认用它；qwen-plus 一轮 4/4、19.82s（`docs/evidence/live-s5-python.json`）。
  大任务（`fixtures/demo-repo` 的 CSV 导入，4 个验收点）走 `--task csv`，单独记录、不混入跨栈对比。
- **既有文件进上下文**（`index_existing_files`，ADR-028 决定 6）：任务 `files[]` 里已存在的
  文件（每文件 120 行 / 6000 字符、最多 6 个、标 `truncated`）随每轮上下文给到模型，
  Test Writer / Executor 提示词要求沿用既有函数名、参数、返回类型。修复前 CSV 任务 3 轮
  0/5——`tests` 按 `list[list[str]]` 写、`impl` 按 `str` 写，两条契约对不上，失败项一字不变；
  修复后 3/5。
- **GateBlocked 转失败项**：写入越界（C-03）与 patch hunk 上下文不匹配原先直接冒泡，
  未值守跑批崩成 traceback。现在拦下后写成失败项（`<scope:executor>`）并**与上一轮真实
  失败项合并**回流——只给一句「你越界了」，模型下一轮不知道该改什么，会原地重复同一动作。
  修复后同一任务第 2 轮因 patch 不匹配被拦、第 3 轮 6/6 通过（3 轮，136.57s）。
  证据：`docs/evidence/live-s5-python-csv-fixed.json`（含三阶段递进的每轮明细）。
- **命令基线路径按真实目录给**：`ruff check src tests` 曾写死，在没有 `src/` 或 `tests/` 的
  仓库上是一条必红命令，而它会被整段回灌进 AGENTS.md §4（等于教后续 Agent 跑错）；
  `compileall -q src` 同理。改为按仓库里真实存在的目录生成，并补两条单测钉住。
- **覆盖率门槛**：实测 78%（branch 口径，10708 语句 / 3174 分支），CI 门槛 75 留 3 点余量，
  注释按实测值更新（原注释还写着「先卡 70」）。
- **无进展早停**：S5 连续两轮「失败用例 + 实现内容摘要」完全一致时提前收口
  （`no_progress` 事件 + needs_human），不再烧最后一轮 LLM 调用；实现变了就不算无进展
  （实测踩过：3 轮红在同 5 条用例上，第 3 轮输入与第 2 轮一模一样）。
- **起不来的命令如实报，不再崩**：Windows 上 `npm` 只有 `npm.CMD`，而网关坚持 shell=False
  （防注入），`CreateProcess` 抛 `WinError 2` 原先会一路冒泡把 S5 崩成 traceback。两层修：
  网关把 `OSError` 归一成 `rc=127 + 无法启动命令`；Verifier 的 `_toolchain_missing` 把
  `.cmd/.bat` 视为「不可直接执行」，在跑之前就明确说「本轮未执行任何测试」。
- **超时用例改为「执行中被杀」**：原用例 `timeout_s=0.01` 配一条瞬间通过的小测试，超时实际
  掐在解释器启动阶段——既没验证「跑到一半被杀」，在 Windows 上还会留下悬挂句柄，让
  `pytest tests` 全量卡在该用例不返回。改为 `sleep 3s` + `0.5s` 超时 + 耗时断言（<2.5s），
  全量 772 passed / 1 failed（已知沙箱 rmdir）/ 5 skipped、105s 正常结束。

### A2 补口续 · live 全链路与归档事实锚定

- **live 模型跑完 9 阶段全链路（S0A→S7）**：`scripts/demo.py --mode live` 一次跑通，232.36s
  （10 条 `stage.finish` 累计 226.08s）；S4 越级执行被门控拦下（exit 2，17ms）、S5 三轮 7/7
  （25,673 tokens）、S6 三段证据 pass、S7 产出候选规则 R-01～R-03。**平台后端是 mock**，
  这条证据只证明「生成层 + 编排 + 门控」整链成立，不证明平台接入。
  证据：`docs/evidence/live-demo-full-chain.json`。
- **归档的「变更清单」不再由模型自由叙述**（[ADR-029](./docs/adr/029-归档变更清单锚定实跑文件.md)）：
  上面那次跑里 S4 拆了 4 个任务、演示只跑 T1，S7 却按整特性写「重写 importer.py、
  新增 tests/test_importer.py」——两个文件根本没动过。现在 `/add` 把实跑写入的文件记进
  `tdd-report.md` 附录（`files[]`），`/archive` 据此注入 `actual_files` 并在 §4 首行原样列出
  `实跑写入：…`，模型的 `changes` 降为说明行；旧产物缺字段时显示「未记录」而不是编。
  回归：`tests/unit/test_archive_facts.py`（5 例）+ `tests/e2e/test_local_pipeline.py` 的链路断言。
- **`/add --all` 有了端到端覆盖**：这条分支（`_run_add` 里 `args.get("all")`）一直没被用例
  走过——演示和所有用例都用 `--task T1`。新增 `tests/e2e/test_add_all.py`：mock 的 plan-task
  扩成 4 个任务，断言 4 个任务全跑、轮次取最大（2 而非求和）、通过数求和（28/28）、
  每个任务都留实跑文件记录；另有「没有 tasks.md 时门控 exit 2」的反向断言。

### A2 补口续 · 超时收掉整棵进程树（[ADR-030](./docs/adr/030-超时按进程树清理与超时余量.md)）

- **超时不再留孤儿**：`ExecutionGateway._run_local` 从 `subprocess.run(timeout=)` 改成
  `Popen` + `communicate(timeout)`；超时后按**进程树**清理——POSIX `killpg(SIGKILL)`
  （命令以 `start_new_session=True` 独占进程组）、Windows `taskkill /F /T`，收尾最多再等
  5s 收残留输出，等不到就按超时返回。起因是本机一次被杀的全量测试留下一个子 pytest，
  它跑的是一条 `assert 1+1==2` 的用例却挂了几小时——旧实现只 `kill()` 直接子进程。
  契约不变：仍是返回结果而非抛异常，`rc=124` 与 `timeout（>Xs）` 文案不动。
- **超时用例的余量修对了**：`test_verifier_handles_timeout` 从「0.5s 超时 / sleep 3」改为
  「2s 超时 / sleep 10 / 断言 < 6s」。实测 venv python 起 `-m pytest` 要 0.3–0.6s，旧参数
  只剩 0.1s 余量，负载一高就掐在解释器启动阶段——正是该用例自己写明「不该这样」的情形。
- 回归：`test_gateway_timeout_kills_the_whole_process_tree`（POSIX 真起「子进程生孙子进程」
  的命令，超时后断言孙子 PID 消失，CI Linux 覆盖）+ `test_kill_tree_uses_taskkill_on_windows`
  （Windows 分支形状）。本机全量 827 passed / 6 skipped / 159s，覆盖率 79%（10795 语句 / 3208 分支）。

### 已知边界

- **mock 档只覆盖登记过的场景**：mock LLM 查表，能产出 Python / Go / Node 三套已登记的 S5 产物；
  换成别的仓库形状或未登记任务，*测试执行*环节仍真实可用（多栈已实测），*代码生成*环节需要
  live 模型（`scripts/live_s5_probe.py` 可复跑，但 CI 不接——CI 没有模型凭证）。
- **容器档只验到形状层**：本机 Docker daemon 不可用（Docker Desktop 缺失、`wsl.exe` 被宿主策略禁止），
  `docker compose config` schema、结构与接收器冒烟三层证据在，但**隔离效果未实跑**，报告里写 `unverified`。
- **真实 OIDC 登录**：RFC 8628 设备流已实现且有单测（`auth oidc-login`），端到端仍需用户自备 IdP
  client_id；真宿主 S1–S7 的实跑证据同样受外部凭证阻塞。
- **跨模型可用性未验证（同日实测，结论为负）**：所有 live 证据都是 qwen-plus 单模型单次。
  换模型跑同一条探针：qwen-turbo 撞账号级 429（`limit_requests`），qwen-max 把
  `steps[].files` 写成字符串、纠错重试后仍不符合 schema，被**精确路径报错拒绝**。
  两个替代模型都没产出可用结果——所以「支持任意 OpenAI 兼容模型」这句不写进 README。
  这次唯一的正面收获是：守门在非遵从模型上确实会红，没把字符串当数组混过去
  （`docs/evidence/live-cross-model.json`）。

## [3.3.0] - 2026-11-09

把「企业研发工具链集成」从一句免责声明变成**两条可验证路径**；真实企业网关仍不接，
也不伪装成接了。相关取舍见 [ADR-021](./docs/adr/021-平台集成采用契约适配与开源组件双路径.md)，
接入手册见 [docs/18](./docs/18-平台契约与接入指南.md)。

### 新增

- **12 端点契约单一事实源**：`specflow/platforms/contract.py::ENDPOINTS`。`HttpPlatform` 改用
  `api_path()` 拼路径，不再自带注释版清单；`doctor` 新增 `platform_contract` 检查项，
  规范与实现不一致直接判 FAIL。
- **黑盒符合性运行器**：`specflow/platforms/conformance.py` + `scripts/platform_conformance.py`
  对任意 `--base-url` 跑 16 项（鉴权 / 404 / 12 端点必填键 / 路径穿越 / pipeline 触发→轮询），
  输出 JSON 报告；不支持的能力记 `SKIP` 而非 `PASS`，严格模式下 SKIP 仍算不通过。
  `--self-test` 起临时 stub，实测 **16 PASS / 0 FAIL / 0 SKIP**。
- **只读启动预检**：`SPECFLOW_PLATFORM_PREFLIGHT=1` 时 `get_platform()` 对 `live` 跑 4 项契约检查、
  对 `oss` 真调 `GET /user` 验身份，不合契约 fail-fast；`doctor` 本身永不发网络请求。
- **`PLATFORM_MODE=oss`（真实开源组件）**：GitHub Actions `workflow_dispatch` 真触发 + 真轮询 run、
  GitHub Issues 承担 docs / feature（真读、真认领、真建、真写绑定评论）、
  GitHub OAuth token 身份（不再自签 HMAC）、可选公网 staging RPC 与 HMAC 响应验签。
  凭证只从环境变量读，缺配置 fail-fast，默认 mock 路径完全不变。
- **适配器符合性检查**：`run_adapter_conformance()` 验证 12 个方法的返回键；
  `docs_ocr` 在 oss 档明确抛 `unsupported`，报告如实输出 **11 PASS / 1 SKIP**，不硬凑 12/12。
- **真实联调隔离**：CI 新增手动触发的 `oss-integration` job 与独立 `oss-smoke.yml`
  （避免 PAT 递归触发），缺凭证明确 `[SKIP]` 并声明不计入联调证据；
  `scripts/oss_live_check.py` 输出真实 run_id / html_url / 结论。
  本机测试全部指向 `127.0.0.1` 假 GitHub 服务，**全程不联网**。
- **文档**：`docs/18-平台契约与接入指南.md`、`docs/adr/021-…`（ADR 索引 20 → 21 篇）；
  README 补四档位说明、契约验证命令与不宣称项。

### 修复

- **中文 feature 名坍缩**：`_slugify()` 会把中文字符全部删掉，导致所有中文需求共用
  `feature/feature` 分支；改为名称 sha256 前缀兜底，保证稳定且互不冲突，新增回归用例。
- **数字口径校正**：v3.2 收尾补了 3 例 ADR-020 回归但文档未同步（写 596、实测 599）；
  本轮统一按 `pytest --collect-only -q` 实测口径：**626 例**（unit 37 文件 / 570、
  contract 4 / 46、e2e 6 / 10），源码 18,901 行、测试 8,834 行。
  `docs/05`、`docs/09` 顶部基线同步，历史 378 / 412 / 452 / 494 / 596 仍作为证据链保留。

### 工程门禁

- 新增 `tests/unit/test_platform_contract.py`、`tests/unit/test_oss_platform.py`、
  `tests/contract/test_platform_conformance.py`、`tests/contract/test_oss_adapter_conformance.py`、
  `tests/conftest.py` 的本地假 GitHub 服务夹具；净增 27 例。
- `ruff check` / `ruff format --check` / `mypy`（70 文件零 ignore）/ `bandit` /
  `check_docs.py --release` / 4 份 workflow YAML 均通过。

### 已知限制（不宣称项）

- 真实企业内网 / docs-shuttle / 企业 CI/CD / SSO-IdP 仍未接入，`oss` 接的是 GitHub 开源组件；
- `docs_ocr` 在 oss 档不支持；规则引擎仍是文本级；审计链是本地文件；
- 本项目始终是个人同构最小实现 / 原理复现，不含任何公司内部资产。

## [3.2.0] - 2026-11-09

把「宣称的工程属性」变成「可验证的工程证据」。全部能力零运行时依赖，均带可复现命令。

### 新增

- **可观测性**：`specflow/observability.py` 提供 Counter / Gauge / Histogram（labels、线程安全、序列数上限）、Prometheus 文本暴露、带 trace_id/span_id 的结构化 JSON 日志；runner 对每个阶段记录结果、耗时、退出码、门控失败数、TDD 轮次。新增 `specflow metrics [--format prometheus]` 与 Web `/metrics`（访问令牌保护）。
- **SLO 与错误预算**：`specflow/slo.py` 计算阶段成功率、延迟 P95、TDD 收敛率与燃尽率；样本不足时明确不判定而不伪造达标。新增 `specflow slo [--days N]`。
- **性能基线**：`benchmarks/benchmark.py` 输出 p50/p95/p99 与「事件/秒」，`baseline.json` 固基线，`--check --threshold 1.5` 阻断退化。
- **灾备演练**：`scripts/dr_drill.py` 三场景（产物删除后恢复 / 审计链篡改定位 / 整链截断与目录删除检测），输出 JSON 报告与 RTO/RPO，失败返回非 0。
- **ADR 体系**：`docs/adr/` 20 篇决策记录（001–012 正典化、013–020 本轮整改）；`scripts/check_docs.py` 强制链接可达、索引完整、编号连续，并支持 `--release` 校验 pyproject 与包内版本一致。
- **公开文档**：`docs/16-灾备与恢复演练.md`、`docs/17-可观测性与SLO.md`。
- **工程可复现**：`py.typed`、`.python-version`、issue 模板、CI 徽章；dev 依赖全部夹上界，pre-commit 的 ruff 版本与 `pyproject` 对齐；修正 `[project.urls]` 指向真实仓库。

### 修复

- **Windows 并发原子写**：`os.replace` 与并发共享读冲突时抛 `PermissionError` 导致写丢失；`atomic_write_text` / `load_json` 增加仅 nt 生效的有限指数退避（POSIX 零开销）。`tests/unit/test_concurrency.py` 锁住该行为。
- **状态损坏静默清零**：`state.json` 顶层非对象或解析失败时隔离为 `.corrupt-<时间戳>` 并从空白状态启动，不再无声吞掉进度（ADR-020）。
- **作业状态与审计顺序**：`JobStore.transition` / `replay` 的审计写入失败改为记录降级原因，不再把「已完成的迁移」误报为失败。
- **Web 控制台绕过审计**：审批 / 运行动作写入防篡改链（意图 + 结果两段）；补 CSRF 双提交、令牌桶限流、安全响应头。
- **审计链吞吐**：新增 `AuditLog.emit_batch()`，一次加锁 / 一次 head 与锚点落盘，哈希链语义与逐条写入完全一致；实测 7 → 348 事件/秒（49×）。

### 工程门禁

- `.github/workflows/ci.yml` 拆为四个独立 job：`static`（ruff check / format / mypy 零 ignore / bandit medium+）、`docs-consistency`（死链 + ADR + 版本）、`test`（3 OS × 2 Python + 覆盖率 + 两档演示）、`perf`（基线退化）。
- 全仓 `ruff format` 落地并通过 `ruff check` / `mypy` / `bandit`。
- 测试从 494 → **596 例**（unit 35 文件 / 550、contract 2 / 36、e2e 6 / 10）：新增可观测、SLO、并发竞态、strict 门控回归、Web 加固，并补齐 doctor / actions / status / openai_compat / stub_server 的直接单测。
- `docs/05`、`docs/09` 顶部标注当前基线，历史 378/412/452 快照保留为证据链；`docs/09 §8` 的「CI 可选」描述改为实际四道门禁。

## [3.1.0] - 2026-11-08

一次性修复 2026-11-08 全量审计发现的全部缺陷（P0 6 项 / P1 14 项 / P2 9 项），
并补齐静态门禁与变更治理。行为变更均带回归测试。

### 安全（P0）

- **规则引擎**：shell 元字符（`|`、`&`、反引号、`$(`、重定向）不再允许白名单短路；
  新增 D-16（管道送进解释器/删除器/外传通道）、D-17（重定向覆写系统或凭证文件）、
  D-18（容器挂载宿主机根）；命令替换载荷递归求值；未命中危险表的复合命令一律降级为人工确认。
- **写入边界**：新增 C-00，只要项目根目录已知，路径穿越与绝对路径越界一律拒绝，与任务上下文解耦。
- **审计链**：拿不到 O_EXCL 锁时抛 `AuditContention` 而不是继续写；锁带 owner/pid/heartbeat 与陈旧回收；
  增加目录外的 `{seq,hash}` 锚点，整体删除链与 head 后 `verify()` 报 `missing` 而非「完整」。
- **幂等语义**：只用 `IDEMPOTENT_METHODS` 白名单缓存写动作；`pipeline_trigger` / `pipeline_status` /
  `docs_get` / `ping` 等只读或触发类方法每次真实调用。
- **审批溯源**：runner 自动批准的产物显式写 `approved_by=verifier:auto`；`gate approve` 写入真实操作人；
  `SPECFLOW_STRICT_GATES=1` 下 S6/S7 拒绝机器自批准。

### 正确性与可用性（P1）

- `--dry-run` 不再推进状态机；`doc_id` 拒绝路径穿越；400 文件上限改为 `break`；
  门控 `artifact_schema.validate()` 只调用一次；修正 ruff 探测的运算符优先级错误。
- staging 校验改读 `tdd-report.md` 的 JSON 附录 verdict，不再用正文正则。
- CLI 顶层对非 `SpecflowError` 异常兜底；runner 把 LLM 缺字段等异常转成带 trace 的 `UsageError`。
- RBAC 平台未返回角色时 fail-closed 为 `viewer`，不再静默获得审批权。
- 签名密钥、令牌、审计链、作业与幂等文件在 POSIX 上收紧到 0600。
- Web 控制台启动时生成一次性访问令牌（URL + HttpOnly Cookie + 请求头三种传递方式），
  所有 API 校验；绑定非本机地址必须显式 `--allow-remote`。
- manifest 哈希加长度前缀与分隔符；阶段契约加载错误改为 thread-local；
  运行时缓存 key 覆盖全部弹性配置；软超时线程池改为全局共享。
- `auth issue` 默认不再把令牌打印到终端（避免进入 shell history），需要明文加 `--show-token`。

### 工程化治理（P1/P2）

- 审计链按 `seq // 1000` 分片、流式读取、`verify(from_seq=...)` 增量校验、
  `rotate(keep=N)` 归档并前移 base 指针；新增 `specflow audit --from-seq / --rotate / --keep`。
- `IdempotencyStore` 增加 TTL、条目上限与内存缓存；`TokenRegistry` 撤销名单有界并记录淘汰数；
  `JobStore` 增加跨进程文件锁、禁止默认重放 passed 作业、job_id 路径穿越校验。
- 配置布尔值非法时 fail-fast（`SPECFLOW_ENTERPRISE=ture` 不再静默变 False）。
- `_ensure_docs` 每次构造都扫描 PRD 目录；`bindings.jsonl` 追加写加跨进程锁；
  平台层不再在导入期依赖企业层（由 `get_platform()` 注入运行时）。
- CI 新增 ruff / mypy / bandit / 覆盖率阈值 / timeout / concurrency / permissions；
  新增 pre-commit、dependabot、CodeQL、release 工作流与 PR 模板。
- 新增 CHANGELOG、SECURITY、CONTRIBUTING、`docs/adr/` 决策记录；
  新增 `specflow metrics --json`、`scripts/dr_drill.py` 灾备演练、多栈 fixture 与性能基线脚本。

### 已知限制

- 规则引擎仍是**文本级**判定（ADR-012），不宣称语义级沙箱；容器只读挂载等边界由部署侧保证。
- hash-chain 能检测篡改，不能阻止有写权限的人把锚点一起删除；`dr_drill.py` 提供外部锚点对照演练。
- 企业能力是 stdlib 本地等价实现，不等于接入真实 SSO / IdP / 分布式追踪 / 告警通道。

## [3.0.0] - 2026-11-07

- 企业级工程属性：hash-chain 审计、RBAC 四角色与 jti 撤销、多 kid 密钥轮换、
  重试/熔断/幂等/软超时代理、CI 作业状态机、组织知识库 CAS 与 provenance。
- 452 项测试；`doctor` 增加企业级 fail-fast 自检。

## [2.0.0] - 2026-11-07

- 本地真实执行后端（真跑 AST + pytest + manifest、真发 staging RPC、HMAC 身份）、
  组织知识库、静态质量门禁、GitHub Actions、Hooks 冒烟；412 项测试。

## [1.4.0] - 2026-11-07

- 9 阶段主链路、4 Hooks、三后端接口、产物契约与门控；378 项测试。
