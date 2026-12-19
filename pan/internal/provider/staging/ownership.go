// Package staging 定义临时转存的归属标记和清理结果。
package staging

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
)

// Owner 使用稳定的账号标识。没有公开账号 ID 的平台用登录凭据区分，
// 只将不可逆摘要随任务落盘，不复制凭据。空值不能作为归属证明。
func Owner(id string) string {
	if id == "" || id == "0" {
		return ""
	}
	sum := sha256.Sum256([]byte(id))
	return hex.EncodeToString(sum[:16])
}

// ErrRetained 表示无法证明归属，保留文件并停止自动清理。
var ErrRetained = errors.New("无法确认是本任务转存的临时副本，已保留，请自行核对网盘")

// ErrAccountChanged 不要标记当前登录失效，切回原账号后仍可重试。
var ErrAccountChanged = errors.New("网盘登录已变更，请切回转存时的账号后重试")
