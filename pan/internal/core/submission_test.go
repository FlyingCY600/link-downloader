package core

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"pandl/internal/config"
	"pandl/internal/queue"
	"pandl/internal/share"
)

func TestShareSubmissionLostReply(t *testing.T) {
	c, dir := newTestCore(t)
	ctx := context.Background()
	link := share.Link{Provider: "fake", ID: "test-share", Pwd: "1234"}
	first, err := c.OpenShare(ctx, link, "")
	if err != nil {
		t.Fatal(err)
	}
	// 引擎已经接单，但回信没到。界面清卡后重新打开，选择顺序也可能不同。
	if _, err := c.AddShareTasks(ctx, first.SessionID, first.Entries, dir); err != nil {
		t.Fatal(err)
	}
	before := c.Queue.List()
	if len(before) != 4 {
		t.Fatalf("首次提交有 %d 个任务", len(before))
	}
	c.CloseShare(first.SessionID)
	next, err := c.OpenShare(ctx, link, "")
	if err != nil {
		t.Fatal(err)
	}
	reversed := slices.Clone(next.Entries)
	slices.Reverse(reversed)
	retry, err := c.AddShareTasks(ctx, next.SessionID, reversed, dir)
	if err != nil || len(retry.Added) != 0 || retry.Duplicate == "" || retry.Duplicate != before[0].BatchID {
		t.Fatalf("重试应只返回原批次号：%v", err)
	}
	if got := c.Queue.List(); len(got) != len(before) || got[0].ID != before[0].ID {
		t.Errorf("丢回信后重试，首次 %d 个，现有 %d 个", len(before), len(got))
	}
	// 只选顶层文件，或另存到不同目录，是新的请求。
	for _, out := range []string{dir, filepath.Join(dir, "other")} {
		if res, err := c.AddShareTasks(ctx, next.SessionID, next.Entries[1:], out); err != nil || len(res.Added) != 1 {
			t.Errorf("改选文件或目录应当可以添加，%v", err)
		}
	}
}

func TestShareSubmissionConcurrentRepeatAndRestart(t *testing.T) {
	c, dir := newTestCore(t)
	ctx := context.Background()
	link := share.Link{Provider: "fake", ID: "private-source", Pwd: "1234"}
	first, err := c.OpenShare(ctx, link, "")
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(dir, first.Entries[1].Name)
	if err := os.WriteFile(path, []byte("keep"), 0600); err != nil {
		t.Fatal(err)
	}
	// 包括“再下一份”这个动作本身在内，同时到达的相同请求只能成功一次。
	var repeat string
	for round := 1; round <= 2; round++ {
		results := make(chan AddResult, 8)
		for range cap(results) {
			go func(id string) {
				res, err := c.SubmitShareTasks(ctx, first.SessionID, first.Entries, dir, id)
				if err != nil {
					t.Error(err)
				}
				results <- res
			}(repeat)
		}
		var accepted int
		var current string
		for range cap(results) {
			res := <-results
			id := res.Duplicate
			if len(res.Added) > 0 {
				accepted++
				id = res.Added[0].BatchID
				for _, v := range res.Added {
					if v.BatchID != id || v.BatchSize != 4 {
						t.Fatal("同批次任务标记不完整")
					}
				}
			}
			if id == "" || id == repeat || (current != "" && current != id) {
				t.Fatal("新任务与重复提示不是同一批")
			}
			current = id
		}
		if accepted != 1 || len(c.Queue.List()) != round*4 {
			t.Fatalf("第 %d 轮成功了 %d 次", round, accepted)
		}
		repeat = current
	}
	before := c.Queue.List()
	_ = c.Queue.Pause(before[0].ID)
	_ = c.Queue.Remove(before[4].ID, false)
	c.Close()
	reopened, err := New(Options{DataDir: c.dataDir, Defaults: config.Defaults(dir)})
	if err != nil {
		t.Fatal(err)
	}
	defer reopened.Close()
	reopened.providers["fake"] = fakeProvider{}
	reopened.Queue.Register("fake", nopResolver{})
	r, err := reopened.OpenShare(ctx, link, "")
	if err != nil {
		t.Fatal(err)
	}
	retry, err := reopened.AddShareTasks(ctx, r.SessionID, r.Entries, dir)
	after := reopened.Queue.List()
	if err != nil || retry.Duplicate != repeat || len(after) != 7 || after[0].ID != before[0].ID ||
		after[0].Status != queue.StatusPaused || after[4].BatchID != repeat || after[4].BatchSize != 3 {
		t.Fatalf("重开后不能复制或重置已接单的批次：%v", err)
	}
	raw, _ := json.Marshal(after)
	if strings.Contains(string(raw), link.ID) || strings.Contains(string(raw), "batchKey") {
		t.Fatal("界面不应收到来源或查重摘要")
	}
	if got, err := os.ReadFile(path); err != nil || string(got) != "keep" {
		t.Fatal("同名的原文件被改动")
	}
}

func TestSubmissionIdentity(t *testing.T) {
	file := share.Entry{ID: "1", Name: "same", Path: "a/same", Size: 10, ModTime: 1}
	key := func(owner string, f share.Entry) string {
		return submissionKey("fake", owner, "s", "out", []share.Entry{f})
	}
	want := key("user", file)
	if key("other", file) == want {
		t.Fatal("不同用户不得相互影响")
	}
	for _, change := range []func(*share.Entry){
		func(f *share.Entry) { f.ID = "2" }, func(f *share.Entry) { f.Path = "b/same" },
		func(f *share.Entry) { f.ModTime++ }, func(f *share.Entry) { f.Size++ },
	} {
		changed := file
		change(&changed)
		if key("user", changed) == want {
			t.Fatal("换件后不应提示同一批")
		}
	}
	tg := func(user, peer, doc int64, ref string) string {
		raw := fmt.Sprintf(`{"peer":{"k":"channel","id":%d},"msg":1,"doc":%d,"ref":"%s"}`, peer, doc, ref)
		// 同一条消息改文案会改变扫描出来的名字，并不改变附件。
		got, err := telegramKey(user, "out", []queue.AddRequest{{Source: json.RawMessage(raw), Name: "sample-" + ref, Size: 10}})
		if err != nil {
			t.Fatal(err)
		}
		return got
	}
	want = tg(1, 2, 3, "old")
	if want != tg(1, 2, 3, "new") || want == tg(2, 2, 3, "old") || want == tg(1, 4, 3, "old") || want == tg(1, 2, 4, "old") {
		t.Fatal("重扫时忽略临时引用，但不能忽略账号、频道或文档的变更")
	}
	c, _ := newTestCore(t)
	builds := 0
	build := func() []queue.AddRequest {
		builds++
		return []queue.AddRequest{{Provider: "fake", Source: json.RawMessage(`{}`)}}
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, _, _, err := c.Queue.Submit(ctx, want, "", build); !errors.Is(err, context.Canceled) || builds != 0 {
		t.Fatal("接单前已取消，不能生成转存计划")
	}
	added, _, _, err := c.Queue.Submit(context.Background(), want, "", build)
	if err != nil || len(added) != 1 {
		t.Fatal("首次提交失败")
	}
	_, _, dup, err := c.Queue.Submit(context.Background(), tg(1, 2, 3, "new"), "", build)
	if err != nil || dup != added[0].BatchID || builds != 1 {
		t.Fatal("重复请求不应生成第二份转存计划")
	}
	if _, _, _, err := c.Queue.Submit(context.Background(), tg(1, 2, 4, "new"), dup, build); err == nil || builds != 1 {
		t.Fatal("旧选择的确认不能授权新选择")
	}
}
