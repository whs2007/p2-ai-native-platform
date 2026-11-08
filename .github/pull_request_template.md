## 变更说明

<!-- 一句话说清做了什么、为什么；行为变更请附复现步骤。 -->

## 类型

- [ ] feat / fix / refactor / test / docs / ci / chore

## 验证

```bash
# 贴出实际跑过的命令（不要贴未运行的命令当作已验证）
```

- [ ] `python -m pytest -o addopts= -q` 通过
- [ ] `ruff check specflow tests scripts` / `ruff format --check` 通过
- [ ] `mypy specflow --ignore-missing-imports` / `bandit -r specflow -ll` 通过
- [ ] `python scripts/demo.py --mode mock --reset` 通过
- [ ] 新增/修改行为有对应测试（含失败分支）

## 治理

- [ ] CHANGELOG 已更新
- [ ] 涉及架构取舍时新增/更新 `docs/adr/ADR-xxx.md`
- [ ] 未引入运行时第三方依赖
- [ ] 未包含个人笔记、凭证、令牌或本地素材
