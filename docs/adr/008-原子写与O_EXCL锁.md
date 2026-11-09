# ADR-008 · 所有落盘走 `tmp + os.replace`，锁用 `O_CREAT|O_EXCL`

- **状态**：已采纳
- **相关**：[04 产物规范](../04-产物规范与Hooks契约.md) · [ADR-013](./013-审计链哈希链与外部锚点.md)

## 背景

两个现实约束：

1. **进程可能在任何一刻被杀**（Ctrl+C、CI 超时、断电）。如果直接 `open(path,'w')` 写，
   崩溃会留下半截 JSON，下次读取直接解析失败——`state.json` 半截意味着整个流程状态丢失；
2. **Windows 没有 `fcntl`**。`flock`、`LOCK_EX` 都用不了，而项目要在三平台同构运行。

## 决策

**原子写**：`util.atomic_write_text()` 统一实现「写同目录临时文件 → `flush` → `os.replace`」。
`os.replace` 在 POSIX 与 Windows 上都是原子替换，因此读者要么看到旧文件、要么看到新文件，
不存在半截状态。

**锁**：用 `O_CREAT|O_EXCL` 创建锁文件表达「独占」，跨平台一致：

| 场景 | 实现 | 位置 |
|---|---|---|
| 产物读写 | 锁文件 + 超时重试 | `artifacts/lock.py` |
| 审计链追加 | 同上，拿不到锁**拒绝写入**并抛 `AuditContention` | `enterprise/audit.py` |
| 作业状态迁移 | `_FileMutex` + 陈旧锁回收（按 mtime 判定） | `enterprise/jobs.py` |
| 平台 bindings | `FileLock` 包住读改写 | `platforms/local.py` |

## 后果

**正面**

- 任意时刻 kill 进程，磁盘上不会出现半个 JSON；
- 三平台同一套锁语义，测试可以在 Windows 上验证并发行为；
- 「拿不到锁」是显式失败而不是静默覆盖，数据一致性可推理。

**代价**

- 每次写入多一次 `rename` 系统调用（实测对 `artifact_save` p50 影响约 0.2ms）；
- `O_EXCL` 锁**不能防止进程崩溃后遗留锁文件**，必须配合「按 mtime 回收陈旧锁」，
  否则一次崩溃会让后续所有写入卡死；
- 锁的粒度是「整个文件」，不是行级，高并发下吞吐受限（这也是 [ADR-017](./017-性能基线与批量审计写入.md)
  引入批量接口的动因）。

## 替代方案

- **`fcntl.flock`**：放弃，Windows 不可用。
- **`msvcrt.locking`**：放弃，POSIX 不可用；两套分支会让测试矩阵翻倍。
- **只依赖单进程（不加锁）**：放弃。hooks 与 CLI 可能并发，Web 控制台也会并发触发。
- **SQLite 做持久层**：放弃。引入持久层与「产物是 git 里的 markdown」这一核心设计冲突。

## 如何验证

```bash
python -m pytest tests/unit/test_lock.py tests/unit/test_store.py tests/unit/test_util.py -q
python -m pytest tests/unit/test_enterprise.py -q -k "lock or stale or chain"
```
