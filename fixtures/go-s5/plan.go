// Package visitplan 是「拜访计划」的 Go 版最小骨架。
//
// 这个 fixture 专门用来验证 S5（/add）在非 Python 栈上的完整链路：
// 测试先落盘 → 首轮实现失败 → go test 失败项回流 → 第二轮修复 → 全绿。
// 仓库里只有类型定义，函数由 TDD 任务实现。
package visitplan

import "time"

// Plan 是拜访计划的一条记录（字段与 CSV 表头一一对应）。
type Plan struct {
	StoreCode string
	StoreName string
	PlanDate  time.Time
	Owner     string
}
