# ADR-004 · Mock LLM 按 scenario 查表，而不是按输入指纹

- **状态**：已采纳
- **相关**：[03 技术方案](../03-技术方案.md) · [09 测试计划](../09-测试计划与验收矩阵.md)

## 背景

流水线有 9 个阶段、TDD 还会重试，每个阶段都调模型。要在**离线**条件下做到：

- 全流程可重复演示（同一命令跑两次，产物一致）；
- 测试能覆盖「首轮失败 → 第二轮转绿」这类分支；
- 不因为提示词微调（多一个空格、改一句措辞）就让所有 mock 数据失效。

## 决策

Mock 客户端用 **scenario 查表**：

- `runner` 在调用前生成 scenario 标识，形如 `<stage-slug>` 或 `<stage-slug>:round<N>`；
- `llm/mock.py` 按 scenario 从 `llm/mock_data.py` 取预置响应；
- 没有匹配时回落到该阶段的默认响应，并记录一次 `mock.miss`，让「漏配」可见而不是静默返回空。

早期方案是「对输入算 sha1 当 key」，已废弃：任何提示词改动都会让整批 mock 失效，
维护成本高且失败原因不直观。

## 后果

**正面**

- 提示词可以自由改，只要阶段契约不变，mock 仍然命中；
- `round` 后缀让「TDD 首轮 fail、次轮 pass」可被精确构造，测试不依赖随机；
- 演示产物稳定，适合放进 CI 做「落盘产物结构」校验。

**代价**

- mock 响应与真实模型输出之间必然有差距，mock 全绿**不等于** live 可用；
  live 只能靠 `tests/e2e/test_platform_live.py`（默认跳过）单独验证；
- scenario 漏配时不会报错，只记 `mock.miss`，需要靠测试断言「全阶段无 miss」兜底；
- 新增阶段必须同步补 mock 数据，否则该阶段在 mock 模式下拿到的是回落响应。

## 替代方案

- **输入指纹（sha1）查表**：放弃，见上。
- **录制回放（record/replay HTTP）**：放弃。需要真实调用与网络，且录制文件体积大、
  对提示词改动同样敏感。
- **随机但受限的生成器**：放弃。测试失去确定性，违背初衷。

## 如何验证

```bash
python -m pytest tests/unit/test_llm.py -q
python scripts/demo.py --mode mock --platform local --reset --workdir .demo/verify-mock
```
