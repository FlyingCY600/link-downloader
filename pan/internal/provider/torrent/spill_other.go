//go:build !windows

package torrent

import "os"

// 安卓和 Linux 直接按偏移写入即可。
func prepareSpill(*os.File) error { return nil }
