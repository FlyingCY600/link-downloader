//go:build !windows && !linux

package fsutil

import "errors"

func RenameNew(src, dst string) error {
	return errors.New("当前系统不支持安全改名")
}
