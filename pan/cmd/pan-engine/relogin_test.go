package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"path/filepath"
	"strings"
	"testing"

	"pandl/internal/account"
	"pandl/internal/config"
	"pandl/internal/core"
	"pandl/internal/share"
)

// 只用临时目录、自制登录标识和本次生成的测试加密器。不启动队列或登录请求。
func TestReloginDispatch(t *testing.T) {
	dir := t.TempDir()
	key, err := account.NewKeyProtector(make([]byte, 32))
	if err != nil {
		t.Fatal(err)
	}
	store, err := account.Open(filepath.Join(dir, "accounts.dat"), key)
	if err != nil {
		t.Fatal(err)
	}
	if err := store.Put(account.Account{Provider: share.Quark, UID: "current"}); err != nil {
		t.Fatal(err)
	}
	c, err := core.New(core.Options{DataDir: dir, Defaults: config.Defaults(t.TempDir()), Protector: key})
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	var out bytes.Buffer
	s := &server{core: c, out: &writer{w: bufio.NewWriter(&out)}, base: context.Background(), inflight: map[int64]context.CancelFunc{}}
	var current string
	for _, a := range c.Accounts() {
		if a.Provider == share.Quark {
			current = a.LoginID
		}
	}
	if current == "" || current == "current" {
		t.Fatal("重登编号缺失或与昵称相同")
	}
	send := func(method, loginID string, deadline int64) string {
		t.Helper()
		out.Reset()
		raw, err := json.Marshal(map[string]any{"provider": share.Quark, "loginId": loginID, "ids": []string{"missing"}})
		if err != nil {
			t.Fatal(err)
		}
		s.handle(request{Method: method, ID: 1, Params: raw, SendBy: deadline})
		s.wg.Wait()
		return out.String()
	}
	for _, method := range []string{"resumeMany", "pauseMany"} {
		if actual := send(method, current, 0); strings.Contains(actual, "error") {
			t.Errorf("%s 忽略已删除任务时不应影响同批其它任务", method)
		}
		if !strings.Contains(send(method, "before", 0), "登录状态已变") || !strings.Contains(send(method, "", 0), "登录状态已变") {
			t.Errorf("%s 接受了旧账号的回执", method)
		}
		if !strings.Contains(send(method, current, 1), "指令已过期") {
			t.Errorf("%s 接受了超时指令", method)
		}
	}
	if err := c.Logout(share.Quark); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(send("resumeMany", current, 0), "登录状态已变") {
		t.Fatal("退出后仍接受自动续传")
	}
}
