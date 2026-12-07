// 拜访计划的 Node 版最小骨架：只有类型定义，函数由 TDD 任务实现。
// fixture 用途：验证 S5（/add）在 node 栈上的完整链路（测试先行 → 失败回流 → 修复）。
//
// 测试脚本固定为 `node --test --test-reporter=tap`：TAP 的行式计数
// （# pass N / # fail N）与 `not ok` 用例名是可解析的，spec 报告器做不到。

export class Plan {
  /**
   * @param {{ storeCode: string, storeName: string, planDate: Date, owner: string }} fields
   */
  constructor({ storeCode, storeName, planDate, owner }) {
    this.storeCode = storeCode;
    this.storeName = storeName;
    this.planDate = planDate;
    this.owner = owner;
  }
}
