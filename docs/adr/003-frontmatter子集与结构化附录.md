# ADR-003 · front-matter 用手写 YAML 子集，复杂结构放正文附录 JSON

- **状态**：已采纳
- **相关**：[04 产物规范](../04-产物规范与Hooks契约.md) · [ADR-001](./001-零运行时依赖.md)

## 背景

产物是「人读的 markdown + 机读的元数据」。元数据需要放 front-matter，但里面有两类东西：

1. **标量**：`status`、`version`、`owner`、`hash` —— 适合 YAML；
2. **结构化数组**：`requirements[]`、`modules[]`、`options[]`、`tasks[]`、`evidence[]`、
   `rules_proposed[]` —— 嵌套深、字段多、要按 schema 强校验。

在 front-matter 里手写 YAML 的嵌套数组，解析器复杂度会指数上升（缩进、引号、换行折叠、类型推断），
而 `git diff` 也会变得难读。

## 决策

- front-matter 只放**标量**与一层 `toc` 列表，用手写子集解析（`specflow/artifacts/frontmatter.py`）；
- 结构化数据统一放在正文末尾的 `## 附录：结构化数据` + ```` ```json ```` 代码块，
  由 `Artifact.appendix()` 读出；
- `artifacts/schema.py` 的强校验读附录，产物契约要求附录而缺失即视为字段不全。

早期版本用 `evidence: []` 这类 front-matter 数组承载，已全部迁移到附录（v2.0 起不再使用）。

## 后果

**正面**

- 解析器只有 ~120 行，边界清楚，容易测；
- 结构化数据是合法 JSON，可以被 `jq`、编辑器、脚本直接处理；
- 人读部分（正文）与机读部分（附录）在文件里物理分离，评审时不会互相干扰。

**代价**

- 「元数据」分裂成两个位置，新人需要先读 04 的约定才知道附录在哪；
- schema 校验要先找附录块，产物缺附录时的报错信息必须明确指向「缺少附录」而不是「字段缺失」；
- 附录 JSON 与正文可能不一致（正文说 pass、附录写 fail），需要跨字段断言兜住
  （`schema.py` 里 `_check_tdd_report` / `_check_qa_report` 就是干这个的）。

## 替代方案

- **全量 YAML（引 pyyaml）**：放弃，见 [ADR-001](./001-零运行时依赖.md)。
- **TOML front-matter**：放弃。markdown 生态惯例是 `---` 包 YAML，换 TOML 会让编辑器高亮与
  静态站点工具链全部失效。
- **把元数据全放 JSON 单文件、正文单独 md**：放弃。产物会变成两份文件，人读时容易看错版本。

## 如何验证

```bash
python -m pytest tests/unit/test_frontmatter.py tests/unit/test_artifact_schema.py -q
python -c "from specflow.artifacts.frontmatter import parse; m,b=parse(open('.demo/metrics-demo/.spec/artifacts/design.md',encoding='utf-8').read()); print(sorted(m))"
```
