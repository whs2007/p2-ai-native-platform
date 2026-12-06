// Package visitsvc 是 A2 出口条件用的最小 Go 目标仓库：
// 只放一条真业务规则（门店编号规范化 + 校验），让「多栈测试运行器」有真测试可跑。
package visitsvc

import (
	"errors"
	"regexp"
	"strings"
)

// ErrEmptyStoreCode 表示门店编号为空。
var ErrEmptyStoreCode = errors.New("store code is empty")

// ErrBadStoreCode 表示门店编号格式不合法。
var ErrBadStoreCode = errors.New("store code must be ST-<digits>")

var storeCodePattern = regexp.MustCompile(`^ST-[0-9]{3,}$`)

// NormalizeStoreCode 去空白、统一大写，并校验格式。
// 门店编号是全系统唯一标识，格式错必须尽早失败，不能落到下游按字符串比较。
func NormalizeStoreCode(raw string) (string, error) {
	code := strings.ToUpper(strings.TrimSpace(raw))
	if code == "" {
		return "", ErrEmptyStoreCode
	}
	if !storeCodePattern.MatchString(code) {
		return "", ErrBadStoreCode
	}
	return code, nil
}
