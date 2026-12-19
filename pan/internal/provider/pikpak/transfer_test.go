package pikpak

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"pandl/internal/account"
	"pandl/internal/engine"
	"pandl/internal/provider/staging"
	"pandl/internal/share"
)

// 登录以后：长视频转存 → 挪进临时文件夹 → 下载 → 放进回收站；给得全的不转存
func TestTransfer(t *testing.T) {
	c := newCloud(t, true)
	c.slow, c.flaky = 2, 1
	r := c.p.Resolver()
	ctx := context.Background()
	short := c.task("short")
	if src, err := r.Resolve(short.ctx(), short.raw, false); err != nil || !strings.HasSuffix(src.URL, "/origin") || len(c.restores) != 0 {
		t.Fatalf("短视频不用转存：%v %d", err, len(c.restores))
	}
	k := c.task("cut")
	src := c.resolve(r, k)
	if src.FileName != "cut.mkv" || src.MaxConns != 8 {
		t.Fatalf("来源：%+v", src)
	}
	c.download(src)
	ts := k.source()
	if ts.Temp != "copy1-cut" || ts.Task != "" || ts.Asked != 0 {
		t.Fatalf("任务里要记着临时文件：%+v", ts)
	}
	dir := ""
	for id, f := range c.files {
		if f["name"] == tempDirName {
			dir = id
		}
	}
	if dir == "" || c.files[ts.Temp]["parent_id"] != dir {
		t.Fatalf("没有挪进临时文件夹：%+v", c.files)
	}
	// 软件重启以后继续：不重新转存，直接取地址
	if src := c.resolve(c.p.Resolver(), k); !strings.HasSuffix(src.URL, "/own/copy1-cut") || len(c.restores) != 1 {
		t.Fatalf("重启后应该接着用那一份：%s，转存 %d 次", src.URL, len(c.restores))
	}
	if err := r.Finish(ctx, k.raw); err != nil || !slices.Equal(c.trashed, []string{"copy1-cut"}) {
		t.Fatalf("下完没有放进回收站：%v %v", err, c.trashed)
	}
	if err := r.Finish(ctx, short.raw); err != nil || len(c.trashed) != 1 {
		t.Fatalf("没转存的不用清理：%v %v", err, c.trashed)
	}
	// 那一份已经进了回收站：再下要重新转存。临时文件夹也被删了：重新建一个
	delete(c.files, dir)
	c.resolve(r, k)
	if ts := k.source(); len(c.restores) != 2 || ts.Temp != "copy2-cut" || c.files[fmt.Sprint(c.files[ts.Temp]["parent_id"])]["name"] != tempDirName {
		t.Fatalf("临时文件没了要重新转存：%v %+v", c.restores, ts)
	}
}

// 免费账号每天只能转存几次：同一个分享里要转存的文件一次全存好
func TestTransferTogether(t *testing.T) {
	c := newCloud(t, true)
	r := c.p.Resolver()
	ctx := context.Background()
	one := int64(len(c.blob))
	want := func(share string, ids ...string) {
		for _, id := range ids {
			c.p.c.plan.add(taskSource{Share: share, Pwd: pass, File: id, Size: one, LocalID: "task-" + id})
		}
	}
	want("VPshare", "cut", "cut2", "cut3", "cut4")
	want("other", "cut9")
	c.limit = 3*one + 10 // 放得下三个
	a, b := c.task("cut2"), c.task("cut")
	c.resolve(r, a)
	if fmt.Sprint(c.restores) != "[[cut2 cut cut3]]" {
		t.Fatalf("应该一次存三个，正要下的排第一：%v", c.restores)
	}
	c.resolve(r, b) // 已经存好了：空间满了也能下
	if len(c.restores) != 1 || b.source().Temp != "copy1-cut" {
		t.Fatalf("已经存好的不用再存：%v %+v", c.restores, b.source())
	}
	// 软件重启以后（内存里的记录没了）到临时文件夹里找
	again, err := account.Open(filepath.Join(t.TempDir(), "x"), nil)
	if err != nil {
		t.Fatal(err)
	}
	acc, _ := c.store.Get(share.PikPak)
	_ = again.Put(acc)
	d := c.task("cut3")
	c.resolve(New(&http.Client{}, again).Resolver(), d)
	if len(c.restores) != 1 || d.source().Temp != "copy1-cut3" {
		t.Fatalf("重启后没有找到存好的那一份：%v %+v", c.restores, d.source())
	}
	// 列表里没写从哪里转存来的：内容一样的也能用
	for _, f := range c.files {
		f["params"] = nil
	}
	e := c.task("cut")
	c.resolve(New(&http.Client{}, again).Resolver(), e)
	if len(c.restores) != 1 || !strings.HasPrefix(e.source().Temp, "copy1-") {
		t.Fatalf("没有用内容一样的那一份：%v %+v", c.restores, e.source())
	}
	// 还没轮到就删了任务：一起存好的那一份也要清理。第一次正好连不上的话，队列再来一次时还要记得它
	hosts := driveHosts
	driveHosts = []string{"http://127.0.0.1:1"}
	if err := r.Finish(ctx, c.task("cut3").raw); err == nil {
		t.Fatal("连不上时应该报错，队列才会再来一次")
	}
	driveHosts = hosts
	if err := r.Finish(ctx, c.task("cut3").raw); err != nil || !slices.Equal(c.trashed, []string{"copy1-cut3"}) {
		t.Fatalf("没清理提前存好的那一份：%v %v", err, c.trashed)
	}
	// 删掉的、下完的以后不再一起存
	c.limit = 100 * one
	_ = r.Finish(ctx, a.raw)
	_ = r.Finish(ctx, b.raw)
	want("VPshare", "cut5")
	c.resolve(r, c.task("cut4"))
	if got := c.restores[len(c.restores)-1]; !slices.Equal(got, []string{"cut4", "cut5"}) {
		t.Fatalf("删掉、下完的还在一起存：%v", got)
	}
}

// 一起存不行时只存这一个；每天的次数用完了就别再试
func TestTransferTogetherRefused(t *testing.T) {
	c := newCloud(t, true)
	r := c.p.Resolver()
	want := func(id string) {
		c.p.c.plan.add(taskSource{Share: "VPshare", Pwd: pass, File: id, Size: 1, LocalID: "task-" + id})
	}
	want("cut")
	want("cut2")
	c.deny = func(ids []string) (int, string) {
		if len(ids) > 1 {
			return 403, "file_sensitive"
		}
		return 0, ""
	}
	c.resolve(r, c.task("cut"))
	if fmt.Sprint(c.restores) != "[[cut cut2] [cut]]" {
		t.Fatalf("一起存不行时应该只存这一个：%v", c.restores)
	}
	c.restores = nil
	c.deny = func([]string) (int, string) { return 400, "task_daily_create_limit" }
	want("cut5")
	k := c.task("cut2")
	_, err := r.Resolve(k.ctx(), k.raw, false)
	if !engine.IsPermanent(err) || !strings.Contains(err.Error(), "次数今天用完了") || len(c.restores) != 1 {
		t.Fatalf("次数用完：%v，试了 %d 次", err, len(c.restores))
	}
	if ts := k.source(); ts.Asked != 0 || ts.Task != "" || ts.Temp != "" {
		t.Fatalf("明确没存进去，不该留记录：%+v", ts)
	}
	if err := r.Finish(context.Background(), k.raw); err != nil || len(c.trashed) != 0 {
		t.Fatalf("没存进去的不用清理：%v %v", err, c.trashed)
	}
}

// 转存请求发出去后断网：存进去了但没收到回答。重试时要找到那一份，不能再存一份
func TestTransferLostAnswer(t *testing.T) {
	for _, what := range []string{"重试", "删除任务"} {
		c := newCloud(t, true)
		r := c.p.Resolver()
		c.tasks = append(c.tasks, map[string]any{"id": "old", "phase": "PHASE_TYPE_COMPLETE", "created_time": time.Now().Add(-time.Hour).Format(time.RFC3339),
			"params": map[string]any{"trace_file_ids": `{"cut":"old-copy"}`}}) // 以前自己存过同一个文件：那一份不能动
		c.lose = true
		k := c.task("cut")
		if _, err := r.Resolve(k.ctx(), k.raw, false); err == nil || engine.IsPermanent(err) {
			t.Fatalf("断网时应该报错、等会儿自动重试：%v", err)
		}
		c.settle()
		if ts := k.source(); ts.Asked == 0 || ts.Temp != "" || len(c.restores) != 1 {
			t.Fatalf("要记下请求过转存：%+v %v", ts, c.restores)
		}
		if what == "删除任务" {
			_ = r.Finish(context.Background(), k.raw)
			if len(c.trashed) != 0 || c.files["copy1-cut"]["parent_id"] != "default" {
				t.Fatalf("仅凭时间和相同源文件不能移动或清理：%v", c.trashed)
			}
			continue
		}
		c.resolve(c.p.Resolver(), k)
		if len(c.restores) != 1 || k.source().Temp != "copy1-cut" {
			t.Fatalf("应该接着用已经存好的那一份：%v %+v", c.restores, k.source())
		}
		_ = r.Finish(context.Background(), k.raw)
		if len(c.trashed) != 0 || c.files["copy1-cut"]["parent_id"] != "default" {
			t.Error("断网后找回的文件只能只读复用")
		}
	}
}

// 请求转存的时间要按服务器的算：本机时间不准时，重试才找得到那次转存
func TestAskedTime(t *testing.T) {
	c := newCloud(t, true)
	k := c.task("cut")
	o, err := c.p.c.open(k.ctx(), "VPshare", pass)
	if err != nil {
		t.Fatal(err)
	}
	ts, asked := k.source(), int64(0)
	ctx := engine.WithSourcePersister(context.Background(), func(raw json.RawMessage) error {
		asked = max(asked, (&kept{raw}).source().Asked)
		return nil
	})
	c.p.c.skew.Store(-time.Hour.Milliseconds()) // 本机比服务器快一小时（每次请求都会更新，所以放在最后改）
	if _, err := c.p.Resolver().restore(ctx, &ts, o.PassToken, []string{"cut"}); err != nil {
		t.Fatal(err)
	}
	if d := time.Now().Unix() - asked; d < 3590 || d > 3610 {
		t.Fatalf("应该记服务器的时间，差了 %d 秒", d)
	}
}

// 转存做到一半时暂停：下次接着等同一个转存任务
func TestTransferPaused(t *testing.T) {
	c := newCloud(t, true)
	c.slow = 1 << 30
	r := c.p.Resolver()
	k := c.task("cut")
	ctx, cancel := context.WithTimeout(k.ctx(), 200*time.Millisecond)
	defer cancel()
	if _, err := r.Resolve(ctx, k.raw, false); !errors.Is(err, context.DeadlineExceeded) || k.source().Task != "task1" {
		t.Fatalf("暂停：%v %+v", err, k.source())
	}
	c.mu.Lock()
	c.slow = 1
	c.mu.Unlock()
	c.resolve(r, k)
	if len(c.restores) != 1 || k.source().Temp != "copy1-cut" {
		t.Fatalf("应该接着等：%v %+v", c.restores, k.source())
	}
}

// 空间不够、转存任务没做成、自己的分享、别的拒绝
func TestTransferRefused(t *testing.T) {
	c := newCloud(t, true)
	r := c.p.Resolver()
	one := int64(len(c.blob))
	fail := func(want ...string) {
		t.Helper()
		k := c.task("cut")
		_, err := r.Resolve(k.ctx(), k.raw, false)
		if !engine.IsPermanent(err) {
			t.Fatalf("应该直接失败：%v", err)
		}
		for _, w := range want {
			if !strings.Contains(err.Error(), w) {
				t.Errorf("应该有「%s」：%v", w, err)
			}
		}
		if ts := k.source(); ts.Temp+ts.Task != "" || ts.Asked != 0 {
			t.Errorf("没存进去不该留记录：%+v", ts)
		}
	}
	c.limit, c.used = 100*one, 100*one-5000
	fail("剩余空间不足", "你的网盘只剩 4 KB", "删掉一些文件", "腾出至少", "再点「重试」")
	c.trash = 2 * one
	fail("清空回收站", "回收站里还占着")
	c.limit = one / 2
	fail("总容量", "扩容")
	if len(c.restores) != 0 {
		t.Fatalf("明知放不下不该去转存：%v", c.restores)
	}
	c.limit, c.used, c.trash = 100*one, 0, 0
	c.deny = func([]string) (int, string) { return 400, "file_space_not_enough" } // 查着够、转存时说不够
	fail("剩余空间不足。下载前")
	c.deny = nil
	c.failTask = "file_space_not_enough"
	fail("剩余空间不足。下载前")
	c.failTask = "something_else"
	fail("没有成功", "没存成", "something_else")
	c.deny = func([]string) (int, string) { return 403, "permission_denied" }
	fail("管理文件", "重新登录")

	// 自己的分享：直接下自己网盘里的原文件，下完不能去动它
	c.deny = func([]string) (int, string) { return 400, "file_restore_own" }
	c.put("cut", "mine", "原文件.mkv", time.Now(), nil)
	k := c.task("cut")
	src := c.resolve(r, k)
	if !strings.HasSuffix(src.URL, "/own/cut") || k.source().Temp != "" {
		t.Fatalf("自己的分享：%s %+v", src.URL, k.source())
	}
	if err := r.Finish(context.Background(), k.raw); err != nil || len(c.trashed) != 0 {
		t.Fatalf("不能动自己的原文件：%v %v", err, c.trashed)
	}
}

// 没登录：说清楚只给多少、要登录；也不会去清理
func TestTransferNeedsLogin(t *testing.T) {
	c := newCloud(t, false)
	r := c.p.Resolver()
	ctx := context.Background()
	k := c.task("cut")
	if _, err := r.Resolve(k.ctx(), k.raw, false); !engine.IsPermanent(err) || !strings.Contains(err.Error(), "前 40%") || !strings.Contains(err.Error(), "登录 PikPak") {
		t.Fatalf("没登录：%v", err)
	}
	if err := r.Finish(ctx, k.raw); err != nil {
		t.Fatalf("没转存过的不用清理：%v", err)
	}
	// 转存以后退出了登录：清理要留到登录以后，继续下载要说明
	raw, _ := json.Marshal(taskSource{Share: "VPshare", Pwd: pass, File: "cut", Size: 1, Temp: "copy"})
	if err := r.Finish(ctx, raw); err == nil {
		t.Fatal("没登录时没法清理，应该报错留着")
	}
	if _, err := r.Resolve(ctx, raw, false); !engine.IsPermanent(err) || !strings.Contains(err.Error(), "还没有登录") {
		t.Fatalf("退出登录后继续下：%v", err)
	}
	if err := r.Sweep(ctx, nil); err != nil {
		t.Fatal(err)
	}
}

// 共享临时目录的旧文件、其他设备的副本都不能仅凭时间和本机无引用清理。
func TestSweep(t *testing.T) {
	c := newCloud(t, true)
	r := c.p.Resolver()
	ctx := context.Background()
	if err := r.Sweep(ctx, nil); err != nil || len(c.files) != 0 {
		t.Fatalf("没有临时文件夹时什么都不用做：%v %v", err, c.files)
	}
	old, now := time.Now().Add(-48*time.Hour), time.Now()
	c.folder("dir", "", tempDirName)
	c.folder("sub", "dir", "子文件夹")
	for id, at := range map[string]time.Time{"stale1": old, "stale2": old, "stale3": old, "fresh": now, "held": old, "waiting": old} {
		c.put(id, "dir", id, at, map[string]any{"original_share_id": "S", "original_file_id": "from-" + id})
	}
	c.put("moved", "dir", "moved", old, nil)
	c.files["moved"]["modified_time"] = now.Format(time.RFC3339) // 刚挪进来
	c.put("mine", "", "自己的文件", old, nil)
	ref := func(ts taskSource) json.RawMessage { raw, _ := json.Marshal(ts); return raw }
	err := r.Sweep(ctx, []json.RawMessage{ref(taskSource{Temp: "held"}), ref(taskSource{Share: "S", File: "from-waiting"}), []byte("坏的")})
	slices.Sort(c.trashed)
	if err != nil || len(c.trashed) != 0 {
		t.Fatalf("清理了：%v %v", c.trashed, err)
	}
}

func TestFinishRequiresTransferOwnership(t *testing.T) {
	ctx := context.Background()
	for _, mode := range []string{"同分享", "仅内容相同", "换账号", "用户移出临时目录", "旧任务"} {
		t.Run(mode, func(t *testing.T) {
			c := newCloud(t, true)
			r := c.p.Resolver()
			k := c.task("cut")
			if mode == "同分享" || mode == "仅内容相同" {
				c.folder("dir", "", tempDirName)
				c.put("other", "dir", "其他设备", time.Now(), map[string]any{"original_share_id": "VPshare", "original_file_id": "cut"})
				if mode == "仅内容相同" {
					c.files["other"]["params"] = nil
					source := k.source()
					source.Hash = c.hash
					k.raw, _ = json.Marshal(source)
				}
				c.resolve(r, k)
				if k.source().Temp != "other" {
					t.Fatal("应能只读复用同内容副本")
				}
			} else if mode == "旧任务" {
				c.folder("dir", "", tempDirName)
				c.put("other", "dir", "其他设备", time.Now(), nil)
				source := k.source()
				source.Temp = "other"
				k.raw, _ = json.Marshal(source)
			} else {
				c.resolve(r, k)
				if mode == "换账号" {
					acc, _ := c.store.Get(share.PikPak)
					c.store.SetExpired(acc)
					if err := r.Finish(ctx, k.raw); err == nil || len(c.trashed) != 0 {
						t.Error("已失效的登录不应发起清理")
					}
					acc.UID = "another"
					_ = c.store.Put(acc)
				} else {
					c.files[k.source().Temp]["parent_id"] = "private"
				}
			}
			_ = r.Finish(ctx, k.raw)
			if len(c.trashed) != 0 {
				t.Fatalf("不应清理：%v", c.trashed)
			}
		})
	}
}

func TestFinishNeverTakesAnotherTaskReceipt(t *testing.T) {
	c := newCloud(t, true)
	r := c.p.Resolver()
	k := c.task("cut")
	c.resolve(r, k)
	other := c.task("cut")
	_ = r.Finish(context.Background(), other.raw)
	if len(c.trashed) != 0 {
		t.Fatalf("同一个分享的另一任务不能认领正在下载的副本：%v", c.trashed)
	}
}

func TestInterruptedTransferOnlyMovesRequestedFiles(t *testing.T) {
	c := newCloud(t, true)
	c.slow = 1 << 30
	r := c.p.Resolver()
	k := c.task("cut")
	ctx, cancel := context.WithTimeout(k.ctx(), 200*time.Millisecond)
	defer cancel()
	if _, err := r.Resolve(ctx, k.raw, false); !errors.Is(err, context.DeadlineExceeded) || k.source().Task == "" {
		t.Fatalf("未记录转存任务：%v", err)
	}
	c.mu.Lock()
	c.slow = 0
	c.put("other", "private", "其他设备", time.Now(), nil)
	c.files["copy1-cut"]["parent_id"] = "private"
	c.tasks[0]["params"] = map[string]any{"trace_file_ids": map[string]string{"cut": "copy1-cut", "extra": "other"}}
	c.mu.Unlock()
	c.resolve(r, k)
	if c.files["other"]["parent_id"] != "private" {
		t.Error("移动了本次没有请求转存的其他文件")
	}
	if c.files["copy1-cut"]["parent_id"] != "private" {
		t.Error("重试时挪回了用户移出的副本")
	}
}

func TestCancelledTransferNeverMovesUserFile(t *testing.T) {
	c := newCloud(t, true)
	c.slow = 1 << 30
	r := c.p.Resolver()
	k := c.task("cut")
	ctx, cancel := context.WithTimeout(k.ctx(), 200*time.Millisecond)
	defer cancel()
	if _, err := r.Resolve(ctx, k.raw, false); !errors.Is(err, context.DeadlineExceeded) || k.source().Task == "" {
		t.Fatalf("未记录转存任务：%v", err)
	}
	c.mu.Lock()
	c.slow = 0
	c.files["copy1-cut"]["parent_id"] = "private"
	c.mu.Unlock()
	_ = r.Finish(context.Background(), k.raw)
	if c.files["copy1-cut"]["parent_id"] != "private" || len(c.trashed) != 0 {
		t.Error("取消等待中的转存不应挪回或删除用户移出的文件")
	}
}

func TestCleanupPersistsEarlyReceipt(t *testing.T) {
	c := newCloud(t, true)
	r := c.p.Resolver()
	k := c.task("cut2")
	c.p.c.plan.add(k.source())
	c.resolve(r, c.task("cut"))
	hosts := driveHosts
	driveHosts = []string{"http://127.0.0.1:1"}
	err := r.Finish(k.ctx(), k.raw)
	driveHosts = hosts
	if err == nil || k.source().Temp != "copy1-cut2" {
		t.Fatalf("批量转存的回执应在尝试清理前保存：%v %v", k.source().Temp, err)
	}
	again := New(&http.Client{}, c.store).Resolver()
	if err := again.Finish(context.Background(), k.raw); err != nil || !slices.Equal(c.trashed, []string{"copy1-cut2"}) {
		t.Fatalf("重启后应只清理对应的副本：%v %v", c.trashed, err)
	}
}

func TestRemoveWhileBatchWaitingForReceipt(t *testing.T) {
	for _, mode := range []string{"retry", "restart", "moved"} {
		t.Run(mode, func(t *testing.T) {
			c := newCloud(t, true)
			r := c.p.Resolver()
			a, b := c.task("cut"), c.task("cut2")
			c.p.c.plan.add(b.source())
			c.put("personal", "default", "cut2(1).mkv", time.Now(), nil)
			var removed bool
			var first error
			ctx := engine.WithSourcePersister(context.Background(), func(raw json.RawMessage) error {
				a.raw = raw
				// 网盘已接收两项转存，尚未返回各副本 ID，此时移除排队项。
				if !removed && a.source().Task != "" {
					removed = true
					first = r.Finish(b.ctx(), b.raw)
				}
				return nil
			})
			if _, err := r.Resolve(ctx, a.raw, false); err != nil {
				t.Fatal(err)
			}
			if !removed || fmt.Sprint(c.restores) != "[[cut cut2]]" || len(c.trashed) != 0 {
				t.Fatalf("未命中等待回执的阶段：%v %v %v", removed, c.restores, c.trashed)
			}
			if first == nil || errors.Is(first, staging.ErrRetained) {
				t.Fatalf("转存还未结束，不能提前结束清理：%v", first)
			}
			switch mode {
			case "restart":
				r = New(&http.Client{}, c.store).Resolver() // 内存里的批量回执已丢失
			case "moved":
				c.files["copy1-cut2"]["parent_id"] = "private"
			}
			err := r.Finish(b.ctx(), b.raw)
			if mode == "retry" {
				if err != nil || !slices.Equal(c.trashed, []string{"copy1-cut2"}) {
					t.Fatalf("重试只应回收被移除项的临时副本：%v %v", err, c.trashed)
				}
			} else if !errors.Is(err, staging.ErrRetained) || len(c.trashed) != 0 {
				t.Fatalf("无法证明归属应明确保留：%v %v", err, c.trashed)
			}
			if c.files["personal"]["parent_id"] != "default" || c.files["copy1-cut"]["trashed"] != false {
				t.Fatal("影响了用户原件或同批的其他任务")
			}
		})
	}
}

func TestRemoveAfterBatchInterruptedWithoutReceipt(t *testing.T) {
	c := newCloud(t, true)
	r := c.p.Resolver()
	a, b := c.task("cut"), c.task("cut2")
	c.p.c.plan.add(b.source())
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	ctx = engine.WithSourcePersister(ctx, func(raw json.RawMessage) error {
		a.raw = raw
		if a.source().Task != "" {
			cancel() // 第一项暂停，网盘已接受批次，尚未拿到副本 ID
		}
		return nil
	})
	if _, err := r.Resolve(ctx, a.raw, false); err == nil || a.source().Task == "" {
		t.Fatalf("未命中等待转存回执的阶段：%v", err)
	}
	if err := r.Finish(b.ctx(), b.raw); !errors.Is(err, staging.ErrRetained) || len(c.trashed) != 0 {
		t.Fatalf("批次中断且没有回执应明确保留：%v %v", err, c.trashed)
	}
}

func TestEarlyCopyPreservesOriginalOwner(t *testing.T) {
	c := newCloud(t, true)
	r := c.p.Resolver()
	k := c.task("cut2")
	c.p.c.plan.add(k.source())
	c.resolve(r, c.task("cut"))
	acc, _ := c.store.Get(share.PikPak)
	acc.UID = "another"
	_ = c.store.Put(acc)
	if err := r.Finish(k.ctx(), k.raw); err == nil || len(c.trashed) != 0 || k.source().Temp != "copy1-cut2" {
		t.Fatalf("更换账号后保留原账号回执，不能误判成功：%v", err)
	}
}

// 提前提醒：哪些文件要登录、登录以后要占多少空间
func TestStage(t *testing.T) {
	c := newCloud(t, false)
	ctx := context.Background()
	s, err := c.p.Open(ctx, link(), pass)
	if err != nil {
		t.Fatal(err)
	}
	ps := s.(*session)
	meta := func(id, mime, duration string, size int64) {
		ps.files[id] = file{ID: id, Size: num(size), Mime: mime, Params: json.RawMessage(`{"duration":"` + duration + `"}`)}
	}
	meta("long", "video/webm", "734", 600<<20)
	meta("short", "video/mp4", "60", 30<<20)
	meta("song", "audio/flac", "300", 31<<20)
	meta("zip", "application/zip", "", 700<<20)
	meta("srt", "text/plain; charset=utf-8", "", 5000)
	meta("new", "video/mp4", "", 32<<20) // 刚上传的没有时长
	meta("jpg", "image/jpeg", "", 4000)
	meta("odd", "", "", 4001)
	for size, want := range map[int64]bool{600 << 20: true, 30 << 20: false, 31 << 20: false, 700 << 20: true, 5000: true, 32 << 20: false,
		4000: false, 4001: false, 123: false} {
		if ps.affects(size) != want {
			t.Errorf("%d：应该是 %v", size, want)
		}
	}
	st, err := ps.Stage(ctx)
	text, warn := st.Note([]int64{600 << 20}, 0)
	if err != nil || !warn || !strings.Contains(text, "这个文件（600.0 MB）要登录才能下全") || ps.DownloadNote() != "" {
		t.Fatalf("没登录：%q %v %v", text, warn, err)
	}
	if text, warn := st.Note([]int64{600 << 20, 700 << 20, 4000}, 1); !warn || !strings.Contains(text, "有 2 个文件要登录才能下全") {
		t.Errorf("两个：%q", text)
	}
	if text, warn := st.Note([]int64{4000}, 1); warn || !strings.Contains(text, "文件夹里") {
		t.Errorf("只有文件夹：%q %v", text, warn)
	}
	if text, _ := st.Note([]int64{4000, 30 << 20}, 0); text != "" {
		t.Errorf("图片、短视频不用提醒：%q", text)
	}

	c.login()
	c.used = 5 << 30
	st, err = ps.Stage(ctx)
	text, warn = st.Note([]int64{600 << 20, 5000}, 0)
	if err != nil || warn || !strings.Contains(text, "网盘剩余 1.00 GB") || !strings.Contains(text, "放进 PikPak 的回收站") || !strings.Contains(text, "5 GB 的全速流量") ||
		strings.Contains(text, "自动删除") {
		t.Errorf("登录了：%q %v %v", text, warn, err)
	}
	if text, warn := st.Note([]int64{600 << 20, 700 << 20}, 0); warn || !strings.Contains(text, "清空回收站后再点「重试」") {
		t.Errorf("一次放不下：%q %v", text, warn)
	}
	c.used = 6<<30 - 100<<20
	st, _ = ps.Stage(ctx)
	if text, warn := st.Note([]int64{700 << 20}, 0); !warn || !strings.Contains(text, "清空回收站，腾出至少 600.0 MB") || !strings.Contains(text, "比你 PikPak 网盘的剩余空间") {
		t.Errorf("放不下：%q %v", text, warn)
	}
	if text, _ := st.Note([]int64{4000}, 0); text != "" {
		t.Errorf("图片直接下，不用提醒：%q", text)
	}
}

// 加进下载列表时记下哪些多半要转存
func TestPlanFromList(t *testing.T) {
	c := newCloud(t, true)
	s, err := c.p.Open(context.Background(), link(), pass)
	if err != nil {
		t.Fatal(err)
	}
	ps := s.(*session)
	ps.files["long"] = file{ID: "long", Size: 10, Mime: "video/webm", Params: json.RawMessage(`{"duration":"734"}`)}
	ps.files["short"] = file{ID: "short", Size: 10, Mime: "video/mp4", Params: json.RawMessage(`{"duration":"34"}`)}
	for _, id := range []string{"long", "short"} {
		if _, err := ps.TaskSource(share.Entry{ID: id}); err != nil {
			t.Fatal(err)
		}
	}
	next := taskSource{Share: "VPshare", Pwd: pass, File: "x"}
	if got := c.p.c.plan.batch(&next, 100); !slices.Equal(got, []string{"x", "long"}) {
		t.Fatalf("一起存的：%v", got)
	}
	if got := c.p.c.plan.batch(&next, -1); !slices.Equal(got, []string{"x"}) {
		t.Fatalf("不知道剩多少时只存一个：%v", got)
	}
}

// 转存这种请求不能重复：第一个域名收到了、但回答丢了时，不能换个域名再发一次
func TestNoRepeat(t *testing.T) {
	c := newCloud(t, true)
	driveHosts = []string{c.srv.URL, strings.Replace(c.srv.URL, "127.0.0.1", "localhost", 1)}
	c.lose = true
	k := c.task("cut")
	if _, err := c.p.Resolver().Resolve(k.ctx(), k.raw, false); err == nil {
		t.Fatal("回答丢了应该报错")
	}
	c.settle()
	if len(c.restores) != 1 {
		t.Fatalf("转存了 %d 次", len(c.restores))
	}
}
