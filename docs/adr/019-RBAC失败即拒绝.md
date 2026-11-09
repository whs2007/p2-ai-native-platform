# ADR-019 · 权限判定失败时按最小权限处理（fail-closed）

- **状态**：已采纳（v3.0 加固）
- **相关**：[ADR-018](./018-控制台令牌与本机绑定.md) · [17 可观测性与SLO](../17-可观测性与SLO.md)

## 背景

RBAC 的角色链是 `viewer < developer < gate-approver < admin`。判定逻辑要读配置、
解析角色、匹配权限。这里必然有失败路径：配置缺失、角色名拼错、权限表里没有这个方法。

失败时有两种处理：

- **fail-open**：判不出来就放行（「大概是内部调用吧」）；
- **fail-closed**：判不出来就拒绝（「没授权就是没授权」）。

原实现在角色缺失时默认 `admin`，属于 fail-open——一个拼错的角色名就能拿到全部权限。

## 决策

- 角色缺失 / 未知 / 解析失败时，**默认落到 `viewer`**（最小权限），而不是 `admin`；
- 权限表对未知方法返回「无权限」，不做「未知即允许」；
- 判定函数只接受显式声明的角色名，遇到未知角色记审计事件（`rbac.unknown_role`）并降级；
- `viewer` 只有读权限集合（`_READ`），写/审批/管理动作必须显式提权。

## 后果

**正面**

- 配置写错不会变成提权漏洞，最坏情况是「功能不可用」，而不是「谁都能批门控」；
- 未知角色会被审计记录，运维能发现配置漂移；
- 权限矩阵可以对着代码逐行核对，没有隐式默认。

**代价**

- 配置错误的表现从「静默可用」变成「功能报错」，初次上手可能觉得「怎么什么都不让做」，
  需要在错误信息里说清「当前角色是 viewer，需要 gate-approver」；
- 多用户场景下需要正确配置角色，否则体验下降；
- 所有新增动作都要显式加进权限表，漏加就是「所有人都不许做」——这是有意的摩擦。

## 替代方案

- **fail-open（默认 admin）**：放弃，见上，是提权漏洞。
- **直接抛异常让流程中断**：放弃。读操作也会被拖死，`status`/`doctor` 失去诊断能力。
- **用 ACL 文件而不是角色**：放弃。角色模型对本项目足够，ACL 增加配置面积。

## 如何验证

```bash
python -m pytest tests/unit/test_roles.py tests/unit/test_enterprise.py -q -k "rbac or role"
python -c "
from specflow.enterprise.rbac import resolve_role
print(resolve_role(''))            # 期望 viewer 或等价的最小角色
print(resolve_role('no-such-role'))# 期望 viewer
"
```
