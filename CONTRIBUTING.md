# 参与贡献

## 环境

- Python ≥ 3.11（CI 覆盖 3.11 / 3.13，Windows / macOS / Linux）
- **运行时零依赖**：`specflow/` 内只能使用标准库。新增第三方依赖需要 ADR 记录理由。
- 开发依赖：`pip install -e ".[dev]"`（pytest）；静态检查工具单独安装：`pip install ruff mypy bandit pytest-cov`。

## 本地一键验证

```bash
python -m specflow doctor                     # 环境自检（fail-fast）
python -m pytest -o addopts= -q              # 全量测试
python -m pytest -q --cov=specflow --cov-report=term-missing
python scripts/demo.py --mode mock --reset   # 离线全流程冒烟
python scripts/hooks_integration_smoke.py    # 宿主 Hooks 协议冒烟
ruff check specflow tests scripts
ruff format --check specflow tests scripts
mypy specflow --ignore-missing-imports
bandit -r specflow -ll
```

推荐安装 pre-commit，让上述检查在提交前自动跑：

```bash
pip install pre-commit && pre-commit install
```

### 改到"环境相关"代码时必须再跑一遍干净副本

```bash
python scripts/verify_clean_checkout.py                     # 全量
python scripts/verify_clean_checkout.py --tests tests/unit  # 只跑受影响目录
```

本地仓库里有 `.pytest-tmp/`、`Temp/`、缓存、历史产物，**它们会掩盖缺陷**。真实案例：
`conftest.py` 把 basetemp 改成"不预建目录"，本机一路全绿；CI 全新检出没有
`.pytest-tmp/` 这个父目录，497 条 `tmp_path` 用例在 setup 阶段全红。

凡是改到 pytest 夹具、临时/缓存目录推导、"目录不存在时怎么办"、路径解析，提交前用上面
这条命令验一遍——它在只含 `git ls-files` 内容的副本里跑（含未提交改动，不含任何产物）。

## 提交规范

- 提交信息：`<type>(<scope>): <一句话>`，type 取 `feat / fix / refactor / test / docs / ci / chore`；
  例：`fix(gate): 严格模式拒绝机器自批准`。
- 一个提交只做一件事；行为变更必须带测试，测试名写明复现场景（如 `test_p0_1_pipe_bypass_denied`）。
- 用户可见的行为变更要同步 `CHANGELOG.md`；架构取舍写 `docs/adr/ADR-xxx.md`，不要只留在提交信息里。
- **不要**在 `skills/*/SKILL.md` 与 `hooks/_support.py` 的降级表之间手工改一边：
  `verify_stage_defs()` / doctor / `tests/unit/test_stage_defs_consistency.py` 会检测漂移。

## 覆盖率基线

CI 当前用 `--cov-fail-under=60` 作为起步门禁（审计报告建议目标 75）。
提升方式：补 `doctor / cli / runner / actions` 的失败分支后，先在 CI 用
`--cov-report=term-missing` 看实测值，再把基线调到「实测值 − 5」并写进 CHANGELOG。
**不要**为了过门禁删除测试或给源码加 `# pragma: no cover` 掩盖真实分支。

## PR 检查清单

- [ ] 全量测试通过，新增测试覆盖失败分支
- [ ] ruff / mypy / bandit 通过
- [ ] 文档与 CHANGELOG 已同步
- [ ] 没有引入运行时第三方依赖
- [ ] 没有把个人笔记、凭证、令牌或本地素材放进仓库
