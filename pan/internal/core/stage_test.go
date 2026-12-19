package core

import (
	"context"
	"errors"
	"strings"
	"testing"

	"pandl/internal/share"
)

// stageShare 是要先转存的假分享；note 不为空表示还没登录。
type stageShare struct {
	fakeSession
	note  string
	stage share.Stage
	err   error
	asked int
}

func (s *stageShare) DownloadNote() string { return s.note }
func (s *stageShare) Stage(ctx context.Context) (share.Stage, error) {
	s.asked++
	return s.stage, s.err
}

type stageProvider struct{ s share.Session }

func (stageProvider) ID() string { return "fake" }
func (p stageProvider) Open(ctx context.Context, link share.Link, pwd string) (share.Session, error) {
	return p.s, nil
}

type busyBytes int64

func (b *busyBytes) StagedBytes() int64 { return int64(*b) }

func TestShareStageNote(t *testing.T) {
	const gb = int64(1) << 30
	c, _ := newTestCore(t)
	ctx := context.Background()
	s := &stageShare{note: "请先登录", stage: share.Stage{Drive: "夸克网盘", Need: true, Why: "会先转存", Free: 2 * gb, Total: 10 * gb}}
	c.providers["fake"] = stageProvider{s}
	busy := new(busyBytes)
	c.stagers["fake"] = busy
	open, err := c.OpenShare(ctx, share.Link{Provider: "fake"}, "")
	if err != nil {
		t.Fatal(err)
	}
	ask := func(size int64) StageNote {
		t.Helper()
		n, err := c.ShareStageNote(ctx, open.SessionID, []int64{size}, 0)
		if err != nil {
			t.Fatal(err)
		}
		return n
	}
	if n := ask(gb); n.Text != s.note || !n.Warn || !n.Login || s.asked != 0 {
		t.Fatalf("没登录时只提醒登录，不查空间：%+v", n)
	}
	s.note = ""
	if n := ask(gb); n.Warn || !strings.Contains(n.Text, "剩余 2.00 GB") {
		t.Fatalf("%+v", n)
	}
	if n := ask(3 * gb); !n.Warn || s.asked != 1 {
		t.Fatalf("换了勾选要重新算，但不用再查一次空间（查了 %d 次）：%+v", s.asked, n)
	}
	// 有文件转存好了在下：剩余空间变了，要重新查，而且它下完会腾出来
	*busy = busyBytes(gb)
	s.stage.Free = gb
	if n := ask(2 * gb); n.Warn || s.asked != 2 || !strings.Contains(n.Text, "剩余 1.00 GB") {
		t.Fatalf("查了 %d 次：%+v", s.asked, n)
	}
	// 查不到剩余空间：照样说要转存
	*busy = 0
	s.stage.Free, s.err = -1, errors.New("断网")
	if n := ask(9 * gb); n.Warn || !strings.Contains(n.Text, "会先转存") || strings.Contains(n.Text, "剩余") {
		t.Fatalf("%+v", n)
	}

	// 不登录下不全：带上「能登录」的记号；登录以后马上换成新的提醒，不等缓存过期
	s.stage, s.err = share.Stage{Drive: "PikPak 网盘", Free: -1, Login: "只给前面一部分", LoginDirs: "长视频要登录"}, nil
	if open, err = c.OpenShare(ctx, share.Link{Provider: "fake"}, ""); err != nil {
		t.Fatal(err)
	}
	if n := ask(gb); !n.Warn || !n.Login || !strings.Contains(n.Text, "这个文件（1.00 GB）要登录才能下全：只给前面一部分") {
		t.Fatalf("%+v", n)
	}
	s.stage = share.Stage{Drive: "PikPak 网盘", Need: true, Why: "会先转存", Free: 2 * gb, After: "下完放进回收站", Affects: func(size int64) bool { return size == gb }}
	if n := ask(gb); n.Warn || n.Login || !strings.Contains(n.Text, "下完放进回收站") {
		t.Fatalf("%+v", n)
	}
	if n := ask(5); n != (StageNote{}) {
		t.Fatalf("不用转存的文件不该提醒：%+v", n)
	}

	c.providers["fake"] = stageProvider{fakeSession{}} // 不用转存的网盘
	if open, err = c.OpenShare(ctx, share.Link{Provider: "fake"}, ""); err != nil {
		t.Fatal(err)
	}
	if n := ask(99 * gb); n != (StageNote{}) {
		t.Fatalf("不用转存的不该提醒：%+v", n)
	}
	if _, err := c.ShareStageNote(ctx, "没有", nil, 0); err == nil {
		t.Fatal("过期的分享应报错")
	}
}
