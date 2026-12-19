package share

import (
	"strings"
	"testing"
)

func TestStageNote(t *testing.T) {
	const gb = int64(1) << 30
	bd := Stage{Drive: "百度网盘", Need: true, Why: "百度不让非会员直接下大文件，要先临时转存到你的网盘", Min: 50 << 20, Free: 3 * gb, Total: 20 * gb, Slow: "非会员限速", After: "保留副本，请手动核对", Room: "手动核对并清理临时副本"}
	qk := Stage{Drive: "夸克网盘", Need: true, Why: "要先临时转存到你的夸克网盘", Free: 3 * gb, Total: 10 * gb}
	unknown := qk
	unknown.Free, unknown.Total = -1, 0
	own := bd
	own.Need = false
	busy := qk
	busy.Free, busy.Busy = gb, 2*gb
	for _, c := range []struct {
		name    string
		s       Stage
		sizes   []int64
		folders int
		want    []string
		not     []string
		warn    bool
	}{
		{"百度小文件不用提醒", bd, []int64{1 << 20, 40 << 20}, 0, nil, nil, false},
		{"百度一个大文件放得下", bd, []int64{2 * gb}, 0, []string{"直接下大文件", "剩余 3.00 GB", "保留副本", "非会员限速"}, []string{"放不下"}, false},
		{"几个加起来放不下", bd, []int64{2 * gb, 2 * gb, 1 << 20}, 0, []string{"一次放不下全部", "手动核对并清理临时副本"}, []string{"清空回收站", "自动删除"}, false},
		{"这个文件比剩余空间大", bd, []int64{5 * gb}, 0, []string{"这个文件（5.00 GB）", "剩余空间（3.00 GB）", "现在下不了", "腾出至少 2.00 GB"}, nil, true},
		{"有两个太大", bd, []int64{5 * gb, 4 * gb, gb}, 0, []string{"有 2 个文件", "腾出至少 2.00 GB"}, nil, true},
		{"比整个网盘还大", bd, []int64{30 * gb}, 0, []string{"总容量（20.00 GB）", "扩容"}, []string{"删掉一些"}, true},
		{"只勾了文件夹", bd, nil, 2, []string{"临时转存"}, nil, false},
		{"夸克小文件也要转存", qk, []int64{1 << 20}, 0, []string{"临时转存到你的夸克网盘（网盘剩余 3.00 GB），只清理能核对归属的副本"}, []string{"限速"}, false},
		{"会员的网盘很大", Stage{Drive: "夸克网盘", Need: true, Why: "会转存", Free: 5 << 40, Total: 6 << 40}, []int64{gb}, 0, []string{"剩余 5.00 TB"}, nil, false},
		{"查不到剩余空间", unknown, []int64{9 * gb}, 0, []string{"临时转存"}, []string{"剩余"}, false},
		{"什么都没勾", qk, nil, 0, nil, nil, false},
		{"正在下的下完会腾出空间", busy, []int64{2 * gb}, 0, []string{"剩余 1.00 GB", "一次放不下全部"}, []string{"下不了"}, false},
		{"腾出来以后还是不够", busy, []int64{4 * gb}, 0, []string{"现在下不了", "腾出至少 1.00 GB"}, nil, true},
		{"自己的分享：只提醒限速", own, []int64{30 * gb}, 0, []string{"非会员限速"}, []string{"转存"}, false},
	} {
		text, warn := c.s.Note(c.sizes, c.folders)
		if warn != c.warn || (len(c.want) == 0) != (text == "") {
			t.Errorf("%s：%q warn=%v", c.name, text, warn)
		}
		for _, w := range c.want {
			if !strings.Contains(text, w) {
				t.Errorf("%s：应该有「%s」：%s", c.name, w, text)
			}
		}
		for _, w := range c.not {
			if strings.Contains(text, w) {
				t.Errorf("%s：不该有「%s」：%s", c.name, w, text)
			}
		}
	}
}
