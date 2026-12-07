# ADR-025：平台真实化——OCR 走可插拔 adapter，身份走 OIDC 设备流 + 本地映射

日期：2026-12-06 ｜ 状态：已采纳 ｜ 影响矩阵：#35 PRD 图片识别（0.5→1）、#39 SSO/OIDC（0.5→1）

## 背景

矩阵两项长期半分：

- **#35**：PRD 图片识别只读 `<image>.ocr.txt` sidecar，没有真 OCR 能力。sidecar 是"人工预置"
  而不是"机器识别"，演示时一问"图片文字哪来的"就露怯。
- **#39**：身份是本地 HMAC 自签自验——机制成立，但拿不到**外部可验的真实身份**；
  "SSO"两个字实际只有本地等价。

## 选项

**OCR：**

- A. 内置 OCR 引擎（PaddleOCR 等作为依赖）——违背零依赖原则，模型几百 MB，装不上也跑不动 CI；
- B. sidecar 原样保留 + 明确"无 OCR"——现状，矩阵分不动；
- C. **可插拔 adapter**：sidecar 优先 → 外部 CLI（tesseract / paddleocr / 自定义命令）→ 都没有
  则 `unsupported` + 原因。

**身份：**

- A. 伪装 SSO（假个 IdP 响应）——造假，直接否；
- B. 只保留本地 HMAC——分不动，且拿不到真实身份；
- C. **OIDC 设备授权流（RFC 8628）**：支持 `github` 预设与标准 discovery issuer，
  拿到真实 IdP 身份后映射成本地 claims 并签发本地 HMAC 令牌，RBAC/审计链路零改动。

## 决定

### OCR（`specflow/platforms/ocr.py`）

1. 解析顺序：sidecar → `SPECFLOW_OCR_CMD`（JSON 数组形式，`{image}` 占位符）→
   PATH 里的 `tesseract` / `paddleocr` → `unsupported`（`provider="none"` + 原因）。
2. **OCR 子进程统一走 ExecutionGateway**（ADR-023）：OCR 不是治理旁路，策略 deny 就是 failed，
   单测里 `rm -rf` 形状的"OCR 命令"被 A-07 拦截有专门用例。
3. 外部 OCR 成功的结果**回写 sidecar 缓存**（尽力而为）：同一文档第二次解析离线可复跑，
   证据链可固化。
4. 每张图片带 `provider` 字段（sidecar / tesseract / none / xxx(failed)），文档级 `provider`
   汇总真实提供方——**不把 sidecar 谎报成机器识别**。
5. 边界声明：命令模板同样受 A-07 文本级策略检查，模板里不能出现 `;`、管道等结构；
   无 OCR 工具链时 `ocr_available=False`，绝不伪造文本。

### OIDC（`specflow/oidc.py` + `specflow auth oidc-login`）

1. RFC 8628 三步：申请设备码 → 轮询令牌（处理 `authorization_pending` / `slow_down` /
   `expired_token`）→ 拉取 userinfo。
2. `github` 为内置预设（device/token/userinfo 三端点，无需 client_secret）；标准 issuer 走
   `/.well-known/openid-configuration` discovery，缺 device 端点的 IdP 明确报配置错误。
3. **身份映射只给默认角色 `[developer]`**——OIDC 登录不自动带审批权，`gate-approver`
   必须本地 `auth issue --role` 显式授予，与 A2-3 的默认收缩一致（fail-closed）。
4. 网络与配置不可用 → `unsupported`（缺配置）或 `failed`（IdP 拒绝/超时/不可达）+ 原因，
   **退出码非 0，不落任何令牌**。
5. transport / post_json / sleep / now 全部可注入：单测零网络跑通全流程。

## 后果

- 矩阵 #35 / #39 达成"真实等价"：OCR 有外部工具链时出真文本（并有缓存固化），
  OIDC 在真实 IdP 下拿到可验身份；两者在无工具链/无网络时**诚实降级并说明**。
- 本地 HMAC 体系不变：OIDC 只是身份来源（claims 的 `idp` 字段标记来源），
  验签、RBAC、审计链零改动。
- 不做：OCR 结果的置信度/版面分析（CLI 直出文本够用）；refresh token 持久化
  （设备流演示场景 TTL 足够）；内置 OCR 引擎（违背零依赖）。

## 验证方式

- `pytest tests/unit/test_b1_platform.py`：13 项（OCR 6 + OIDC 7），含策略 deny、
  unsupported 诚实性、缓存回写、pending→ok 轮询、expired_token、IdP 不可达。
- `specflow auth oidc-login`（无配置）：输出 unsupported 原因，退出码 3，不落令牌。
- 有真实 IdP 凭证时：`specflow auth oidc-login --issuer github --client-id <id>` 全流程。

## 勘误（2026-12-07）：标准 discovery issuer 此前实际不可用

上文的「支持 `github` 预设与标准 discovery issuer」在当时**只对 GitHub 成立**：
discovery 文档里的设备授权端点叫 `device_authorization_endpoint`，而 `_endpoints()`
按原始键返回、`device_login()` 取的是 `device_endpoint`——KeyError 被兜成
「设备码申请失败」，任何非 GitHub 的 IdP 都登不上。凭证再齐也走不通。

修复：`_endpoints()` 归一化时就改名成 `device_endpoint`，与 `GITHUB_DEVICE` 同一套键；
顺手删掉从未被读取的死字段 `userinfo_style`，并让 provider 判定统一 `strip().lower()`。
回归用例 `test_endpoints_discovery_normalizes_device_authorization_key` 与
`test_device_login_through_discovery_end_to_end` 锁住这条契约（`oidc.py` 65% → 87%）。

教训：凡是"实现完成、只差外部凭证"的结论，都必须有一条**不依赖外部凭证**的
端到端用例证明链路本身是通的——否则堵住的是代码，不是环境。
