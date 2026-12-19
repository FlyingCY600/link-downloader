package queue

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"pandl/internal/engine"
	"pandl/internal/fsutil"
	"pandl/internal/provider/staging"
)

type blockedCleanup struct {
	started chan struct{}
	release chan struct{}
	swept   chan []json.RawMessage
	calls   atomic.Int32
}

func (r *blockedCleanup) Resolve(context.Context, json.RawMessage, bool) (*engine.Source, error) {
	return nil, errors.New("测试任务不应下载")
}

func (r *blockedCleanup) Finish(ctx context.Context, source json.RawMessage) error {
	if r.calls.Add(1) == 1 {
		close(r.started)
	}
	select {
	case <-r.release:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

func (r *blockedCleanup) Sweep(ctx context.Context, refs []json.RawMessage) error {
	r.swept <- refs
	return nil
}

func cleanupTemp(raw json.RawMessage) string {
	var s tsrc
	if json.Unmarshal(raw, &s) != nil {
		return ""
	}
	return s.Temp
}

func TestCleanupRetryRemainsRecoverableWhileRunning(t *testing.T) {
	dataDir, dlDir := t.TempDir(), t.TempDir()
	first := json.RawMessage(`{"temp":"first"}`)
	second := json.RawMessage(`{"temp":"second"}`)
	if err := fsutil.WriteJSON(filepath.Join(dataDir, "tasks.json"), map[string]any{"tasks": []Task{}, "cleanups": []Cleanup{{Provider: "blocked", Source: first, Tries: 1}}}); err != nil {
		t.Fatal(err)
	}
	m, err := New(Options{DataDir: dataDir, Defaults: defaultsFor(dlDir)})
	if err != nil {
		t.Fatal(err)
	}
	r := &blockedCleanup{started: make(chan struct{}), release: make(chan struct{}), swept: make(chan []json.RawMessage, 1)}
	m.Register("blocked", r)
	m.Start()
	// 失败路径也必须放行 Finish，确保 m.Close 不被测试本身阻塞。
	defer m.Close()
	defer close(r.release)
	select {
	case <-r.started:
	case <-time.After(5 * time.Second):
		t.Fatal("清理未启动")
	}
	select {
	case refs := <-r.swept:
		if len(refs) != 1 || cleanupTemp(refs[0]) != "first" {
			t.Fatalf("Sweep 必须保留正在重试的临时文件：%s", refs)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("残留扫描未启动")
	}
	m.mu.Lock()
	m.addCleanupLocked("blocked", second, errors.New("新增待清理"))
	m.retryCleanupsLocked() // 已有一批运行时，不能同时启动第二批。
	// marker 用来确认读取到的是重试开始之后写入的磁盘快照，而非旧文件。
	m.tasks["marker"] = &Task{ID: "marker", Status: StatusPaused}
	m.order = append(m.order, "marker")
	m.saveLocked()
	m.mu.Unlock()
	var saved struct {
		Tasks    []Task    `json:"tasks"`
		Cleanups []Cleanup `json:"cleanups"`
	}
	waitFor(t, "写入运行中清理的快照", func() bool {
		if fsutil.ReadJSON(m.tasksPath(), &saved) != nil {
			return false
		}
		return len(saved.Tasks) == 1 && saved.Tasks[0].ID == "marker"
	})
	if len(saved.Cleanups) != 2 || cleanupTemp(saved.Cleanups[0].Source) != "first" {
		t.Fatalf("重试未结束前磁盘必须保留原记录和新记录：%+v", saved.Cleanups)
	}
	if got := r.calls.Load(); got != 1 {
		t.Fatalf("不应重复启动清理：%d", got)
	}
	// 放行第一批；新增的 second 必须留下供后续重试，不能被第一批覆盖。
	r.release <- struct{}{}
	waitFor(t, "第一批清理结束", func() bool {
		m.mu.Lock()
		defer m.mu.Unlock()
		return len(m.cleanups) == 1 && cleanupTemp(m.cleanups[0].Source) == "second"
	})
	m.Close()
	restored, err := New(Options{DataDir: dataDir, Defaults: defaultsFor(dlDir)})
	if err != nil {
		t.Fatal(err)
	}
	defer restored.Close()
	if len(restored.cleanups) != 1 || cleanupTemp(restored.cleanups[0].Source) != "second" {
		t.Fatalf("重启后应保留后来追加的记录：%+v", restored.cleanups)
	}
}

func TestRemovedTaskCleanupIsRecordedBeforeFirstAttempt(t *testing.T) {
	dataDir, dlDir := t.TempDir(), t.TempDir()
	source := json.RawMessage(`{"temp":"removed"}`)
	path := filepath.Join(dataDir, "tasks.json")
	if err := fsutil.WriteJSON(path, map[string]any{"tasks": []Task{{ID: "remove-me", Provider: "blocked", Source: source, Status: StatusPaused}}}); err != nil {
		t.Fatal(err)
	}
	m, err := New(Options{DataDir: dataDir, Defaults: defaultsFor(dlDir)})
	if err != nil {
		t.Fatal(err)
	}
	r := &blockedCleanup{started: make(chan struct{}), release: make(chan struct{}), swept: make(chan []json.RawMessage, 1)}
	m.Register("blocked", r)
	m.Start()
	defer m.Close()
	defer close(r.release)
	if err := m.Remove("remove-me", false); err != nil {
		t.Fatal(err)
	}
	select {
	case <-r.started:
	case <-time.After(5 * time.Second):
		t.Fatal("首次清理未启动")
	}
	var saved struct {
		Tasks    []Task    `json:"tasks"`
		Cleanups []Cleanup `json:"cleanups"`
	}
	waitFor(t, "写入删除任务后的快照", func() bool {
		return fsutil.ReadJSON(path, &saved) == nil && len(saved.Tasks) == 0
	})
	if len(saved.Cleanups) != 1 || cleanupTemp(saved.Cleanups[0].Source) != "removed" {
		t.Fatalf("任务消失前必须留下首次清理的恢复记录：%+v", saved.Cleanups)
	}
}

type delayedCleanup struct {
	first, second atomic.Int32
}

func TestCleanupAfterFiftyFailuresSurvivesRestart(t *testing.T) {
	dir, downloads := t.TempDir(), t.TempDir()
	if err := fsutil.WriteJSON(filepath.Join(dir, "tasks.json"), map[string]any{"tasks": []Task{}, "cleanups": []Cleanup{{Provider: "test", Source: json.RawMessage("1"), Tries: 49}}}); err != nil {
		t.Fatal(err)
	}
	m, err := New(Options{DataDir: dir, Defaults: defaultsFor(downloads)})
	if err != nil {
		t.Fatal(err)
	}
	defer m.Close()
	r := &delayedCleanup{}
	m.Register("test", r)
	m.Start()
	waitFor(t, "第 50 次清理结束", func() bool { m.mu.Lock(); defer m.mu.Unlock(); return !m.cleanupRunning && r.first.Load() == 1 })
	if m.PendingCleanups() != 1 {
		t.Fatalf("第 50 次失败后丢失待清理记录")
	}
	m.mu.Lock()
	m.retryCleanupsLocked()
	m.mu.Unlock()
	waitFor(t, "到达上限后的定时重试", func() bool { m.mu.Lock(); defer m.mu.Unlock(); return !m.cleanupRunning })
	if r.first.Load() != 1 {
		t.Error("到达上限后不应每轮都重试")
	}
	m.Close()
	again, err := New(Options{DataDir: dir, Defaults: defaultsFor(downloads)})
	if err != nil {
		t.Fatal(err)
	}
	defer again.Close()
	if len(again.cleanups) != 1 || again.cleanups[0].Tries != 50 || again.cleanups[0].LastErr == "" || string(again.cleanups[0].Source) != "1" {
		t.Fatalf("待清理记录未完整保存：%+v", again.cleanups)
	}
	good := &blockedCleanup{started: make(chan struct{}), release: make(chan struct{}), swept: make(chan []json.RawMessage, 1)}
	close(good.release)
	again.Register("test", good)
	again.Start()
	waitFor(t, "恢复网络后重新清理", func() bool { return again.PendingCleanups() == 0 && good.calls.Load() == 1 })
}

type keptCleanup struct{ delayedCleanup }

type updatingCleanup struct{ delayedCleanup }

func TestCleanupThrottlesOldRowsAndServesNewRows(t *testing.T) {
	dir, downloads := t.TempDir(), t.TempDir()
	rows := make([]Cleanup, 25)
	for i := range rows {
		rows[i] = Cleanup{Provider: "test", Source: json.RawMessage("1"), Tries: 49}
	}
	rows = append(rows, Cleanup{Provider: "test", Source: json.RawMessage("2")})
	if err := fsutil.WriteJSON(filepath.Join(dir, "tasks.json"), map[string]any{"tasks": []Task{}, "cleanups": rows}); err != nil {
		t.Fatal(err)
	}
	m, err := New(Options{DataDir: dir, Defaults: defaultsFor(downloads)})
	if err != nil {
		t.Fatal(err)
	}
	defer m.Close()
	r := &delayedCleanup{}
	m.Register("test", r)
	m.Start()
	done := func() bool { m.mu.Lock(); defer m.mu.Unlock(); return !m.cleanupRunning }
	waitFor(t, "分批清理", done)
	if r.first.Load() != 20 || r.second.Load() != 1 || m.PendingCleanups() != 25 {
		t.Fatalf("第一批重试应限 20 件，首次清理仍然执行：%d %d", r.first.Load(), r.second.Load())
	}
	m.mu.Lock()
	m.retryCleanupsLocked()
	m.mu.Unlock()
	waitFor(t, "剩余 5 项", done)
	if r.first.Load() != 25 || m.PendingCleanups() != 25 {
		t.Fatalf("未轮到的记录应先于降频项重试：%d", r.first.Load())
	}
}

func (r *updatingCleanup) Finish(ctx context.Context, raw json.RawMessage) error {
	r.first.Add(1)
	if err := engine.PersistSource(ctx, json.RawMessage(`{"temp":"verified"}`)); err != nil {
		return err
	}
	return errors.New("清理时网络中断")
}

func TestCleanupUpdatedReceiptSurvivesRestart(t *testing.T) {
	dir, downloads := t.TempDir(), t.TempDir()
	if err := fsutil.WriteJSON(filepath.Join(dir, "tasks.json"), map[string]any{"tasks": []Task{}, "cleanups": []Cleanup{{Provider: "test", Source: json.RawMessage(`{"task":"pending"}`)}}}); err != nil {
		t.Fatal(err)
	}
	m, err := New(Options{DataDir: dir, Defaults: defaultsFor(downloads)})
	if err != nil {
		t.Fatal(err)
	}
	defer m.Close()
	r := &updatingCleanup{}
	m.Register("test", r)
	m.Start()
	waitFor(t, "第一次清理结束", func() bool { m.mu.Lock(); defer m.mu.Unlock(); return !m.cleanupRunning && r.first.Load() == 1 })
	m.Close()
	again, err := New(Options{DataDir: dir, Defaults: defaultsFor(downloads)})
	if err != nil {
		t.Fatal(err)
	}
	defer again.Close()
	if len(again.cleanups) != 1 || cleanupTemp(again.cleanups[0].Source) != "verified" {
		t.Fatal("重启后丢失了后来收到的转存回执")
	}
}

func (r *keptCleanup) Finish(context.Context, json.RawMessage) error {
	r.first.Add(1)
	return staging.ErrRetained
}

func TestRetainedCleanupOnlyCountsAndDoesNotRetry(t *testing.T) {
	dir, downloads := t.TempDir(), t.TempDir()
	rows := make([]Cleanup, 32)
	for i := range rows {
		rows[i] = Cleanup{Provider: "test", Source: json.RawMessage(`{"secret":"example"}`)}
	}
	if err := fsutil.WriteJSON(filepath.Join(dir, "tasks.json"), map[string]any{"tasks": []Task{}, "cleanups": rows}); err != nil {
		t.Fatal(err)
	}
	r := &keptCleanup{}
	for i := 0; i < 2; i++ {
		m, err := New(Options{DataDir: dir, Defaults: defaultsFor(downloads)})
		if err != nil {
			t.Fatal(err)
		}
		defer m.Close()
		m.Register("test", r)
		m.Start()
		waitFor(t, "保留记录合并", func() bool { m.mu.Lock(); defer m.mu.Unlock(); return !m.cleanupRunning })
		m.Close()
		if got := m.CleanupCounts(); got.Pending != 0 || got.Retained != 32 || r.first.Load() != 32 || len(m.cleanups) != 1 || string(m.cleanups[0].Source) != "{}" {
			t.Fatalf("无归属的记录应合并计数且不保留敏感信息，不应再次尝试删除：%+v %d", got, r.first.Load())
		}
	}
}

func (r *delayedCleanup) Resolve(context.Context, json.RawMessage, bool) (*engine.Source, error) {
	return &engine.Source{Size: 1, Open: func(context.Context, int64, int64) (io.ReadCloser, error) {
		return io.NopCloser(strings.NewReader("x")), nil
	}}, nil
}

func (r *delayedCleanup) Finish(_ context.Context, data json.RawMessage) error {
	if string(data) == "1" {
		r.first.Add(1)
		return errors.New("暂时不可用")
	}
	r.second.Add(1)
	return nil
}

func TestNewCompletionDoesNotRetryOldCleanup(t *testing.T) {
	m := newManager(t, t.TempDir(), t.TempDir(), newRecorder(), nil)
	defer m.Close()
	r := &delayedCleanup{}
	m.Register("fake", r)
	for _, key := range []string{"1", "2", "3"} {
		v, err := m.Add(AddRequest{Provider: "fake", Name: key, Source: json.RawMessage(key)})
		if err != nil {
			t.Fatal(err)
		}
		waitFor(t, "完成并善后", func() bool {
			m.mu.Lock()
			defer m.mu.Unlock()
			return !m.cleanupRunning && m.tasks[v.ID].Status == StatusCompleted
		})
	}
	if r.first.Load() != 1 || r.second.Load() != 2 || m.PendingCleanups() != 1 {
		t.Fatalf("首次失败应留待定时重试，实际调用 %d 次，其余 %d 次", r.first.Load(), r.second.Load())
	}
	m.mu.Lock()
	m.retryCleanupsLocked()
	m.mu.Unlock()
	waitFor(t, "定时重试", func() bool { return r.first.Load() == 2 })
	if r.second.Load() != 2 {
		t.Fatal("其他已清理的任务被重复处理")
	}
}
