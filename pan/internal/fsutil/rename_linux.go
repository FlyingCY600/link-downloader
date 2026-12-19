package fsutil

import (
	"errors"
	"golang.org/x/sys/unix"
	"os"
)

// 测试里替换，模拟不认防覆盖标志的文件系统。
var renameNoReplace = func(src, dst string) error {
	return unix.Renameat2(unix.AT_FDCWD, src, unix.AT_FDCWD, dst, unix.RENAME_NOREPLACE)
}

// 安卓和 Linux 优先用原子防覆盖改名。安卓共享存储（下载目录）等文件系统不认这个标志，
// 目标不存在时也返回 EINVAL，旧内核或其他文件系统返回 ENOSYS、ENOTSUP。这时先确认目标
// 不存在再普通改名，与 2.9.0 相同。安卓共享存储拒绝硬链接，不能用它代替。
func RenameNew(src, dst string) error {
	err := renameNoReplace(src, dst)
	if errors.Is(err, unix.EINVAL) || errors.Is(err, unix.ENOSYS) || errors.Is(err, unix.ENOTSUP) {
		if _, statErr := os.Lstat(dst); statErr == nil {
			err = unix.EEXIST
		} else if !os.IsNotExist(statErr) {
			return statErr
		} else {
			return os.Rename(src, dst)
		}
	}
	if err != nil {
		return &os.LinkError{Op: "rename", Old: src, New: dst, Err: err}
	}
	return nil
}
