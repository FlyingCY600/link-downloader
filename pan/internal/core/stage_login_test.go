package core

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"testing"
	"time"

	"pandl/internal/account"
	"pandl/internal/share"
)

type stageLogin struct {
	checkLogin
	provider string
}

func (l *stageLogin) Provider() string { return l.provider }

func TestAccountNotesExplainTemporaryCopies(t *testing.T) {
	c, _ := newTestCore(t)
	for provider, want := range map[string][]string{
		share.Quark:  {"直接下载", "必要时", "核对归属"},
		share.Baidu:  {"保留", "手动核对"},
		share.Pan123: {"保留", "手动核对"},
		share.PikPak: {"核对归属", "回收站"},
	} {
		note := c.view(provider).Note
		for _, s := range want {
			if !strings.Contains(note, s) {
				t.Errorf("%s 的账号提示未说明 %q，实际为 %q", provider, s, note)
			}
		}
	}
}

// 夸克的 UID 有时只是昵称，两个同名账号不应共用一次重登回执。
func TestLoginReceiptSameNickname(t *testing.T) {
	c, _ := newTestCore(t)
	p := share.Quark
	login := &scriptLogin{state: account.QRConfirmed}
	c.loginers[p] = login
	confirm := func(cookie string) string {
		t.Helper()
		login.acc = &account.Account{Provider: p, UID: "same", Nickname: "same", Cookies: map[string]string{"__pus": cookie}}
		reply, err := c.PollQRLogin(context.Background(), p, "one")
		if err != nil {
			t.Fatal(err)
		}
		raw, _ := json.Marshal(reply.Account)
		var got struct {
			LoginID string `json:"loginId"`
		}
		if json.Unmarshal(raw, &got) != nil || got.LoginID == cookie || got.LoginID == "same" {
			t.Fatal("不能把凭证或昵称作为重登编号")
		}
		return got.LoginID
	}
	first, next := confirm("old"), confirm("new")
	if first == "" || next == "" || first == next {
		t.Fatal("同名账号重登的两次回执无法区分")
	}
	for _, wait := range []bool{false, true} {
		if c.AfterLogin(p, first, []string{"missing"}, wait) == nil || c.AfterLogin(p, next, []string{"missing"}, wait) != nil {
			t.Fatal("重登回执只应接受当前账号")
		}
	}
	used, _ := c.accounts.Get(p)
	c.accounts.SetExpired(used)
	if c.AfterLogin(p, next, nil, false) == nil {
		t.Fatal("已失效账号不能恢复任务")
	}
}

type stageDrive struct {
	fakeSession
	core     *Core
	provider string
	err      error
	calls    int
	onStage  func()
}

func (s *stageDrive) DownloadNote() string {
	if s.provider != share.PikPak && s.core.accounts.Expired(s.provider) {
		return "登录已失效，请重新扫码"
	}
	return ""
}

func (s *stageDrive) Stage(context.Context) (share.Stage, error) {
	s.calls++
	if s.onStage != nil {
		s.onStage()
	}
	if s.provider == share.PikPak && s.core.accounts.Expired(s.provider) {
		return share.Stage{Login: "登录已失效，请重新登录", Affects: func(n int64) bool { return n > 10 }}, nil
	}
	return share.Stage{Drive: "测试网盘", Need: true, Why: "需转存", Free: -1}, s.err
}

func TestSpaceLoginReplacedOrCancelled(t *testing.T) {
	c, _ := newTestCore(t)
	const p = share.Quark
	save := func(id string) {
		if err := c.accounts.Put(account.Account{Provider: p, UID: "同名", Cookies: map[string]string{"__pus": id}}); err != nil {
			t.Fatal(err)
		}
	}
	save("one")
	l := &stageLogin{provider: p}
	l.set(func(a account.Account) (account.Account, error) { return a, account.ErrExpired })
	c.loginers[p] = l
	s := &stageDrive{core: c, provider: p, err: account.ErrExpired}
	c.sessions[p] = &openShare{link: share.Link{Provider: p}, sess: s, lastUsed: time.Now()}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := c.ShareStageNote(ctx, p, []int64{20}, 0); !errors.Is(err, context.Canceled) || s.calls != 0 {
		t.Errorf("取消后仍查了 %d 次容量，错误：%v", s.calls, err)
	}
	s.onStage = func() { save("two") }
	note, err := c.ShareStageNote(context.Background(), p, []int64{20}, 0)
	if err != nil || note.Text != "" || l.count() != 0 || c.accounts.Expired(p) {
		t.Fatalf("换账号后不应使用原来的容量和登录状态：%+v, %v", note, err)
	}
	s.err, s.onStage = nil, nil
	note, err = c.ShareStageNote(context.Background(), p, []int64{20}, 0)
	if err != nil || note.Text == "" || note.Login || s.calls != 2 {
		t.Errorf("换号后应重新查容量：%+v, %v, 查询次数 %d", note, err, s.calls)
	}
}

func TestSpaceLoginCheck(t *testing.T) {
	offline := errors.New("网络未连接")
	for _, tc := range []struct {
		name               string
		stageErr, checkErr error
		wantExpired        bool
		wantChecks         int
	}{
		{"失效", fmt.Errorf("容量：%w", account.ErrExpired), account.ErrExpired, true, 1},
		{"只有查空间报失效", account.ErrExpired, nil, false, 1},
		{"确认登录时断网", account.ErrExpired, offline, false, 1},
		{"查空间断网", offline, account.ErrExpired, false, 0},
		{"普通失败", errors.New("访问频繁，请稍后登录"), account.ErrExpired, false, 0},
		{"正常", nil, nil, false, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			c, _ := newTestCore(t)
			for _, p := range []string{share.Baidu, share.Quark, share.PikPak} {
				if err := c.accounts.Put(account.Account{Provider: p, UID: "one", Token: "saved"}); err != nil {
					t.Fatal(err)
				}
				c.setAsked(p, time.Now()) // 刚刚验证过，容量接口却拒绝了。
				l := &stageLogin{provider: p}
				l.set(func(a account.Account) (account.Account, error) { return a, tc.checkErr })
				c.loginers[p] = l
				s := &stageDrive{core: c, provider: p, err: tc.stageErr}
				c.sessions[p] = &openShare{link: share.Link{Provider: p}, sess: s, lastUsed: time.Now()}
				query := func(n int64) StageNote {
					note, err := c.ShareStageNote(context.Background(), p, []int64{n}, 0)
					if err != nil {
						t.Fatal(err)
					}
					return note
				}
				for range 2 {
					note := query(20)
					if note.Login != tc.wantExpired || note.Text == "" || tc.wantExpired && (!note.Warn || !strings.Contains(note.Text, "失效")) {
						t.Errorf("%s 空间提示不符：%+v", p, note)
					}
				}
				if got, ok := c.accounts.Get(p); !ok || got.Token != "saved" || l.count() != tc.wantChecks || c.accounts.Expired(p) != tc.wantExpired {
					t.Errorf("%s 验证了 %d 次，失效=%v", p, l.count(), c.accounts.Expired(p))
				}
				if tc.wantExpired && p == share.PikPak && query(1).Login {
					t.Error("PikPak 不用登录的短视频不应被拦住")
				}
				if tc.wantExpired {
					l.set(loginOK)
					s.err = nil
					if _, err := c.RefreshAccount(context.Background(), p, true); err != nil {
						t.Fatal(err)
					}
					if note := query(20); note.Login || note.Text == "" || s.calls < 2 {
						t.Errorf("%s 复查成功后仍保留旧提醒", p)
					}
				}
			}
		})
	}
}
