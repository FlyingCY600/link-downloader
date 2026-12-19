//go:build windows

package torrent

import (
	"os"

	"golang.org/x/sys/windows"
)

// 未选文件可能只要最后一块的几个字节。按原偏移写入前启用稀疏文件，
// 避免 NTFS 为前面未下载的部分分配空间。移动盘不支持时仍使用普通文件。
func prepareSpill(f *os.File) error {
	var n uint32
	err := windows.DeviceIoControl(windows.Handle(f.Fd()), windows.FSCTL_SET_SPARSE, nil, 0, nil, 0, &n, nil)
	return spillSparseResult(err)
}

func spillSparseResult(err error) error {
	switch err {
	case windows.ERROR_INVALID_FUNCTION, windows.ERROR_NOT_SUPPORTED, windows.ERROR_INVALID_PARAMETER:
		return nil
	}
	return err
}
