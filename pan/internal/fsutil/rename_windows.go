package fsutil

import (
	"golang.org/x/sys/windows"
	"os"
)

// RenameNew 仅在目标不存在时改名，避免目录检查到真正改名之间覆盖后来出现的文件。
func RenameNew(src, dst string) error {
	a, err := windows.UTF16PtrFromString(src)
	if err != nil {
		return err
	}
	b, err := windows.UTF16PtrFromString(dst)
	if err != nil {
		return err
	}
	if err = windows.MoveFile(a, b); err != nil {
		return &os.LinkError{Op: "rename", Old: src, New: dst, Err: err}
	}
	return nil
}
