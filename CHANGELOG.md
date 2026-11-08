# Changelog

本文件记录 specflow 的可发布变更。格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循语义化版本。**验证数据与过程汇报不放这里，也不放 README**。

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
