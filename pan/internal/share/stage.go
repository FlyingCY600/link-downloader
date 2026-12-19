package share

import (
	"context"
	"fmt"
	"unicode/utf8"

	"pandl/internal/engine"
)

// Stager 由下载前可能要先临时转存到自己网盘的平台实现（夸克；百度非会员的大文件）。
type Stager interface {
	Stage(ctx context.Context) (Stage, error)
}

// Stage 说明下载前要不要先转存、网盘还放得下多少。界面据此提前提醒，不用等下载失败了才知道空间不够。
type Stage struct {
	Optional bool   // 可能可以直接下载，此时不能因为转存空间不足提前判失败
	Drive    string // 网盘名，如「百度网盘」
	Need     bool   // 要转存（没登录、会员、自己的分享都不用）
	Why      string // 为什么要转存（放在最前面的一句，不带标点）
	Min      int64  // 多大以上的文件才要转存，0 = 都要
	// Affects 不为 nil 时按它判断某个大小的文件要不要转存（PikPak 看的是视频有多长，不是文件多大）
	Affects func(size int64) bool
	Free    int64  // 网盘剩余空间，查不到为 -1
	Busy    int64  // 正在下载的临时文件占了多少（下完就删，会腾出来）
	Total   int64  // 网盘总容量，不知道为 0
	Slow    string // 限速提醒，没有为空
	After   string // 下完以后临时文件怎么处理，空 = 自动删除、腾出空间；不为空 = 会一直占着空间，直到用户自己清理
	Room    string // 空间不够时怎么腾（放在「请先」后面），空 = 在网盘 App 里删掉一些文件

	// 还没登录：不登录下不全的文件为什么下不全；只勾了还没读过的文件夹时说的话。没有这种限制时都为空。
	Login, LoginDirs string
}

// your 写成「你百度网盘」「你 PikPak 网盘」（英文名前面空一格）。
func (s Stage) your() string {
	if s.Drive != "" && s.Drive[0] < utf8.RuneSelf {
		return "你 " + s.Drive
	}
	return "你" + s.Drive
}

// Note 按勾选的文件写提醒。sizes 是文件大小，folders 是整个勾上的文件夹有几个（里面的大小还不知道）。
// warn 为真表示有文件下不了。不用提醒时返回空。
func (s Stage) Note(sizes []int64, folders int) (text string, warn bool) {
	var n, tooBig int
	var sum, biggest int64
	for _, size := range sizes {
		if size < max(s.Min, 1) || s.Affects != nil && !s.Affects(size) {
			continue
		}
		n++
		sum += size
		biggest = max(biggest, size)
		if s.Free >= 0 && size > s.Free+s.Busy {
			tooBig++
		}
	}
	if n == 0 && folders == 0 {
		return "", false
	}
	which := func(n int) string {
		if len(sizes) == 1 && folders == 0 {
			return "这个文件（" + engine.HumanSize(biggest) + "）"
		}
		return fmt.Sprintf("有 %d 个文件", n)
	}
	if s.Login != "" {
		if n == 0 {
			return s.LoginDirs, false
		}
		return which(n) + "要登录才能下全：" + s.Login, true
	}
	if !s.Need {
		return s.Slow, false
	}
	if s.Optional {
		note := s.Why
		if s.Free >= 0 {
			note += "（网盘剩余 " + engine.HumanSize(s.Free) + "）"
		}
		if tooBig > 0 {
			note += "。如需转存，网盘剩余空间可能不足"
		}
		return note + "。只清理能核对归属的副本", false
	}
	if tooBig > 0 {
		if s.Total > 0 && biggest > s.Total {
			return fmt.Sprintf("%s比%s的总容量（%s）还大，下不了：%s，要先给网盘扩容", which(tooBig), s.your(), engine.HumanSize(s.Total), s.Why), true
		}
		room := s.Room
		if room == "" {
			room = "在" + s.Drive + " App 里删掉一些文件"
		}
		return fmt.Sprintf("%s比%s的剩余空间（%s）还大，现在下不了：%s。请先%s，腾出至少 %s",
			which(tooBig), s.your(), engine.HumanSize(s.Free), s.Why, room, engine.HumanSize(biggest-s.Free-s.Busy)), true
	}
	text = s.Why
	if s.Free >= 0 {
		text += "（网盘剩余 " + engine.HumanSize(s.Free) + "）"
	}
	after, again := s.After, "请腾出空间后再点「重试」"
	if after == "" {
		after, again = "只清理能核对归属的副本", "清理成功后再转存下一个"
	} else if s.Room != "" {
		again = "请先" + s.Room + "后再点「重试」"
	}
	text += "，" + after
	if s.Free >= 0 && sum > s.Free {
		text += "。空间一次放不下全部，" + again
	}
	if s.Slow != "" {
		text += "。" + s.Slow
	}
	return text, false
}
