# ADR-006 · 一致性 hash 只覆盖正文，不覆盖 front-matter

- **状态**：已采纳
- **相关**：[04 产物规范](../04-产物规范与Hooks契约.md)

## 背景

产物需要防篡改：`approved` 的产物被人改过正文，门控应当拒绝。
直觉做法是对整个文件算 hash——但这会把**时间戳、状态、版本号**一起算进去，
于是每次「状态从 draft 改成 approved」都会让 hash 变化，而内容其实没变。

结果是：任何元数据写入都被判定为「篡改」，门控永远过不去。

## 决策

- hash = `sha256(normalized_body)` 前 12 位，**只对 `---` 之后的正文**计算；
- 正文在计算前做归一化（统一换行、去尾部空白、折叠多余空行），避免空白差异造成假篡改；
- front-matter 里的 `hash` 字段记录该值，`approved` 状态下重算不一致即视为被改过；
- 时间戳统一为带时区偏移的 ISO8601，跨平台可比。

## 后果

**正面**

- 状态迁移、版本 bump、owner 变更都不会误触发「篡改」；
- 同一份正文在任何机器、任何换行风格下得到同一个 hash，测试与比对稳定；
- 前端/脚本可以只凭 hash 判断「内容有没有变」，不必解析全文。

**代价**

- **只保护正文**：直接改 front-matter（例如把 `status: draft` 手改成 `approved`）不会被 hash 发现。
  这是明确接受的取舍——front-matter 的权威性由「谁能写文件」和审计链来保证，而不是 hash；
- 归一化规则本身成为契约的一部分，改动会让所有历史 hash 失效，需要配合版本迁移；
- 需要有测试锁住「换行差异不改变 hash」和「正文改一个字 hash 必变」。

## 替代方案

- **整文件 hash**：放弃，见上（元数据写入即误报）。
- **正文 + 选定元数据字段（status/version 参与）**：放弃。仍然会被合法的状态迁移打破，
  且「哪些字段参与」会变成新的隐式知识。
- **只做 git 层面的完整性**：放弃。产物可能不在 git 里（`.spec/` 常被忽略）。

## 如何验证

```bash
python -m pytest tests/unit/test_store.py tests/unit/test_frontmatter.py -q
python -c "
from specflow.util import sha256_12
print(sha256_12('a\r\nb'), sha256_12('a\nb'))  # 归一化后应相同
"
```
