package queue

import (
	"context"
	"encoding/json"
	"hash/crc64"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"pandl/internal/config"
	"pandl/internal/engine"
)

const singleGood = "abcdefghij"

type singleSource struct {
	badFirst bool
	verify   bool
	before   func(string) error
	after    func(string) error
	attempts atomic.Int32
	start    atomic.Int64
}

func (r *singleSource) Resolve(context.Context, json.RawMessage, bool) (*engine.Source, error) {
	body := singleGood
	if r.attempts.Add(1) == 1 && r.badFirst {
		body = "Xbcdefghij"
	}
	s := &engine.Source{Size: int64(len(body)), MaxConns: 1}
	s.Open = func(ctx context.Context, off, end int64) (io.ReadCloser, error) {
		r.start.Store(off)
		return io.NopCloser(strings.NewReader(body[off:end])), nil
	}
	if r.verify {
		crc := crc64.Checksum([]byte(singleGood), crc64.MakeTable(crc64.ECMA))
		s.VerifyName = "CRC64"
		s.Verify = func(ctx context.Context, path string) error {
			if r.before != nil {
				if err := r.before(path); err != nil {
					return err
				}
			}
			if err := engine.VerifyCRC64(crc)(ctx, path); err != nil {
				return err
			}
			if r.after != nil {
				return r.after(path)
			}
			return nil
		}
	}
	return s, nil
}

func singleTask(t *testing.T, m *Manager, r *singleSource) string {
	t.Helper()
	m.Register("single", r)
	got, err := m.Add(AddRequest{Provider: "single", Name: "a.bin", Size: int64(len(singleGood)), Source: json.RawMessage("{}")})
	if err != nil {
		t.Fatal(err)
	}
	return got.ID
}

func singleResult(t *testing.T, m *Manager, id string) TaskView {
	t.Helper()
	waitFor(t, "单文件任务结束", func() bool {
		s := status(m, id)
		return s == StatusFailed || s == StatusCompleted
	})
	v, err := m.Get(id)
	if err != nil {
		t.Fatal(err)
	}
	return v
}

func TestCorruptSingleRetry(t *testing.T) {
	dl := t.TempDir()
	m := newManager(t, t.TempDir(), dl, nil, func(s *config.Settings) { s.MaxAutoRetries = 0 })
	defer m.Close()
	neighbor := singleResult(t, m, singleTask(t, m, &singleSource{verify: true}))
	id := singleTask(t, m, &singleSource{badFirst: true, verify: true})
	got := singleResult(t, m, id)
	if got.Status != StatusFailed || !strings.Contains(got.Error, "校验失败") {
		t.Fatalf("坏内容须报校验失败，实际 %s %s", got.Status, got.Error)
	}
	if _, err := os.Lstat(got.FilePath + partialExt); !os.IsNotExist(err) {
		t.Fatalf("本任务坏文件未清除：%v", err)
	}
	if err := m.Resume(id); err != nil {
		t.Fatal(err)
	}
	got = singleResult(t, m, id)
	if got.Status != StatusCompleted || got.Verified != "CRC64" || got.FilePath == neighbor.FilePath {
		t.Errorf("坏件删除后原任务应能重试：%s %s %s", got.Status, got.Error, got.Verified)
	} else {
		sameFile(t, got.FilePath, []byte(singleGood))
	}
	if err := m.Remove(id, true); err != nil {
		t.Fatal(err)
	}
	sameFile(t, neighbor.FilePath, []byte(singleGood))
}

// 旧版校验失败时已删坏件、进度已清零，但 tasks.json 里留着该文件的旧登记。
func TestRetryLegacyCorruptSingle(t *testing.T) {
	dir, dl := t.TempDir(), t.TempDir()
	path := filepath.Join(dl, "legacy.bin")
	part := path + partialExt
	if err := os.WriteFile(part, []byte("broken"), 0600); err != nil {
		t.Fatal(err)
	}
	old, ok := identify(part, "", false)
	if !ok {
		t.Fatal("无法定位旧件")
	}
	if err := os.Remove(part); err != nil {
		t.Fatal(err)
	}
	task := Task{ID: "legacy", Provider: "single", Name: "legacy.bin", FilePath: path, SaveDir: dl,
		Status: StatusFailed, Error: engine.ErrCorrupted.Error(), State: engine.State{Size: -1},
		Tracking: true, Outputs: []OutputFile{old}, Source: json.RawMessage("{}")}
	b, err := json.Marshal(map[string]any{"tasks": []Task{task}})
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "tasks.json"), b, 0600); err != nil {
		t.Fatal(err)
	}
	m := newManager(t, dir, dl, nil, nil)
	defer m.Close()
	m.Register("single", &singleSource{verify: true})
	if err := m.Resume(task.ID); err != nil {
		t.Fatal(err)
	}
	got := singleResult(t, m, task.ID)
	if got.Status != StatusCompleted || got.Verified != "CRC64" {
		t.Fatalf("旧版校验失败的原任务不能重试：%s %s", got.Status, got.Error)
	}
	sameFile(t, path, []byte(singleGood))
}

func TestReplacedSingleDuringVerify(t *testing.T) {
	for _, when := range []string{"before", "after"} {
		t.Run(when, func(t *testing.T) {
			dl := t.TempDir()
			m := newManager(t, t.TempDir(), dl, nil, func(s *config.Settings) { s.MaxAutoRetries = 0 })
			defer m.Close()
			neighbor := singleResult(t, m, singleTask(t, m, &singleSource{verify: true}))
			user := []byte("keep-me!!!")
			swap := func(p string) error {
				info, err := os.Stat(p)
				if err != nil {
					return err
				}
				if err := os.Rename(p, p+".original"); err != nil {
					return err
				}
				if err := os.WriteFile(p, user, 0600); err != nil {
					return err
				}
				return os.Chtimes(p, info.ModTime(), info.ModTime())
			}
			r := &singleSource{verify: true}
			if when == "before" {
				r.before = swap
			} else {
				r.after = swap
			}
			got := singleResult(t, m, singleTask(t, m, r))
			if got.Status != StatusFailed || !strings.Contains(got.Error, "已变动") || got.Verified != "" {
				t.Errorf("不能误删或交付替换件：%s %s %s", got.Status, got.Error, got.Verified)
			}
			if err := m.Remove(got.ID, true); err != nil {
				t.Fatal(err)
			}
			sameFile(t, neighbor.FilePath, []byte(singleGood))
			sameFile(t, got.FilePath+partialExt+".original", []byte(singleGood))
			sameFile(t, got.FilePath+partialExt, user)
		})
	}
}

func TestStaleSingleAfterCrash(t *testing.T) {
	for _, tc := range []string{"changed", "untracked", "matched"} {
		t.Run(tc, func(t *testing.T) {
			dir, dl := t.TempDir(), t.TempDir()
			final := filepath.Join(dl, "a.bin")
			part, other := final+partialExt, final+".neighbor"
			if err := os.WriteFile(other, []byte("neighbor"), 0600); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(part, []byte("abcd......"), 0600); err != nil {
				t.Fatal(err)
			}
			before, ok := identify(part, "", false)
			if !ok {
				t.Fatal("无法记录原件身份")
			}
			task := Task{ID: "crash", Status: StatusRunning, Tracking: true, SaveDir: dl,
				Provider: "single", Source: json.RawMessage("{}"), FilePath: final, Name: "a.bin",
				Size: 10, Downloaded: 4, Outputs: []OutputFile{before},
				State: engine.State{Started: true, Size: 10, Segments: []engine.Segment{{End: 10, Done: 4}}}}
			if tc != "matched" {
				// 两次存盘之间继续有写入，前几字节也可能已被改坏。ID 仍相同。
				if err := os.WriteFile(part, []byte("Xbcdef...."), 0600); err != nil {
					t.Fatal(err)
				}
				old := time.Unix(1000000000, 0)
				if err := os.Chtimes(part, old, old); err != nil {
					t.Fatal(err)
				}
				if after, ok := identify(part, "", false); !ok || before.ID != after.ID || before == after {
					t.Fatal("未构造出登记进度落后于文件的条件")
				}
				if tc == "untracked" {
					task.Outputs = nil
				}
			}
			b, err := json.Marshal(map[string]any{"tasks": []Task{task}})
			if err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(dir, "tasks.json"), b, 0600); err != nil {
				t.Fatal(err)
			}
			m, err := New(Options{DataDir: dir, Defaults: config.Defaults(dl)})
			if err != nil {
				t.Fatal(err)
			}
			defer m.Close()
			r := &singleSource{}
			m.Register("single", r)
			m.Start()
			got := singleResult(t, m, task.ID)
			if got.Status != StatusCompleted {
				t.Errorf("异常退出后应能安全完成，实际 %s %s", got.Status, got.Error)
			} else {
				sameFile(t, got.FilePath, []byte(singleGood))
			}
			if tc != "matched" && (!strings.Contains(got.Notice, "保留") || r.start.Load() != 0) {
				t.Errorf("无法核实旧进度时须说明保留并从头下载：%q %d", got.Notice, r.start.Load())
			}
			if tc == "matched" && r.start.Load() != 4 {
				t.Error("记录相符时应从确认的进度续传")
			}
			if err := m.Remove(task.ID, true); err != nil {
				t.Fatal(err)
			}
			sameFile(t, other, []byte("neighbor"))
			if tc != "matched" {
				sameFile(t, part, []byte("Xbcdef...."))
			}
		})
	}
}

func TestChangedBeforeSingleOpen(t *testing.T) {
	dl := t.TempDir()
	m := newManager(t, t.TempDir(), dl, nil, func(s *config.Settings) { s.MaxAutoRetries = 0 })
	defer m.Close()
	// 排队时创建的空临时文件，在探测大小期间被原地写入。打开写入前不应截断，
	// 即使因为拒绝写入而失败，移除任务时仍然不能认领这份外来内容。
	part := filepath.Join(dl, "test.bin") + partialExt
	body := []byte("user data")
	fs := fileServer{data: []byte(singleGood)}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		if req.Header.Get("Range") == "bytes=0-0" {
			if err := os.WriteFile(part, body, 0600); err != nil {
				t.Error(err)
			}
			m.tick(true)
		}
		fs.ServeHTTP(w, req)
	}))
	defer srv.Close()
	m.Register("probe", &verifyResolver{url: srv.URL, plain: true})
	v, err := m.Add(AddRequest{Provider: "probe", Name: "test.bin", Size: -1, Source: json.RawMessage("{}")})
	if err != nil {
		t.Fatal(err)
	}
	got := singleResult(t, m, v.ID)
	if got.Status != StatusFailed || !strings.Contains(got.Error, "已变动") {
		t.Errorf("误用了变动的临时文件：%s %s", got.Status, got.Error)
	}
	sameFile(t, part, body)
	rep, err := m.RemoveManyWithReport(context.Background(), []string{v.ID}, true)
	if err != nil || rep.Kept != 1 || rep.Deleted != 0 {
		t.Errorf("移除任务误认领外来内容：%v %+v", err, rep)
	}
	sameFile(t, part, body)
}

type exitAfterReconnect struct {
	m     *Manager
	calls atomic.Int32
}

func (r *exitAfterReconnect) Resolve(context.Context, json.RawMessage, bool) (*engine.Source, error) {
	attempt := r.calls.Add(1)
	return &engine.Source{Size: 10, MaxChunk: 2, MaxConns: 1, Open: func(ctx context.Context, off, end int64) (io.ReadCloser, error) {
		if attempt == 1 && off == 2 {
			return nil, syscall.ENETDOWN
		}
		if attempt == 2 && off == 4 {
			r.m.tick(true)
			if err := r.m.flush(); err != nil {
				return nil, engine.Permanent(err)
			}
			time.Sleep(20 * time.Millisecond)
		}
		if attempt == 2 && off == 6 {
			os.Exit(29) // 确实又写了两个字节，在下一次进度保存前退出，不执行 Close。
		}
		return io.NopCloser(strings.NewReader(singleGood[off:end])), nil
	}}, nil
}

func TestHardExitBetweenSingleCheckpoints(t *testing.T) {
	const key = "PANDL_TEST_SINGLE_HARD_EXIT"
	if dir := os.Getenv(key); dir != "" {
		m := newManager(t, dir, dir, nil, nil)
		m.Register("exit", &exitAfterReconnect{m: m})
		if _, err := m.Add(AddRequest{Provider: "exit", Name: "one.bin", Source: json.RawMessage("{}"), Size: 10}); err != nil {
			t.Fatal(err)
		}
		time.Sleep(15 * time.Second)
		t.Fatal("子进程没有到达重连后的硬退出点")
	}
	dir := t.TempDir()
	ctx, cancel := context.WithTimeout(context.Background(), 25*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, os.Args[0], "-test.run=^TestHardExitBetweenSingleCheckpoints$", "-test.timeout=20s")
	cmd.Env = append(os.Environ(), key+"="+dir)
	if out, err := cmd.CombinedOutput(); cmd.ProcessState == nil || cmd.ProcessState.ExitCode() != 29 {
		t.Fatalf("硬退出测试进程异常：%v %s", err, out)
	}
	m, err := New(Options{DataDir: dir, Defaults: config.Defaults(dir)})
	if err != nil {
		t.Fatal(err)
	}
	defer m.Close()
	if len(m.order) != 1 {
		t.Fatal("重连后进度没有存盘")
	}
	saved := m.tasks[m.order[0]]
	if len(saved.Outputs) != 1 || len(saved.State.Segments) != 1 || saved.State.Segments[0].Done != 4 || saved.Crashes != 1 {
		t.Fatalf("未在已存四字节后退出：%+v", saved)
	}
	part := saved.workingPath()
	written := []byte("abcdef\x00\x00\x00\x00")
	sameFile(t, part, written)
	after, ok := identify(part, "", false)
	if !ok || after.ID != saved.Outputs[0].ID {
		t.Fatal("无法定位子进程的临时文件")
	}
	stale := after != saved.Outputs[0]
	r := &singleSource{}
	m.Register("exit", r)
	m.Start()
	got := singleResult(t, m, saved.ID)
	if got.Status != StatusCompleted {
		t.Fatalf("重连后硬退出不能恢复：%s %s", got.Status, got.Error)
	}
	t.Logf("已存 4 字节，实际 6 字节，文件记录滞后=%t，恢复起点=%d", stale, r.start.Load())
	sameFile(t, got.FilePath, []byte(singleGood))
	if err := m.Remove(got.ID, true); err != nil {
		t.Fatal(err)
	}
	if stale {
		if r.start.Load() != 0 || !strings.Contains(got.Notice, "保留") {
			t.Fatal("未说明原件保留，或误用了滞后的断点")
		}
		sameFile(t, part, written)
	} else if r.start.Load() != 4 {
		t.Fatal("文件快照一致时应只续已存的四个字节")
	}
}
