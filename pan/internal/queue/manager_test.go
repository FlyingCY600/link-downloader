package queue

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"pandl/internal/account"
	"pandl/internal/config"
	"pandl/internal/engine"
	"pandl/internal/provider/direct"
)

// fileServer 是支持 Range、可调速度的测试文件服务器。
type fileServer struct {
	data   []byte
	name   string
	slow   time.Duration // 每 32KB 睡多久。开始用以后要改，用 setSlow
	status int
	tail   <-chan struct{} // 非空时暂扣文件最后一块，保证能在下载中途测试移除、重启
	mu     sync.Mutex      // 管 slow：测试改它的时候，上一个请求可能还没收尾
}

func (s *fileServer) setSlow(d time.Duration) { s.mu.Lock(); s.slow = d; s.mu.Unlock() }
func (s *fileServer) nap() time.Duration      { s.mu.Lock(); defer s.mu.Unlock(); return s.slow }

func (s *fileServer) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if s.status != 0 {
		w.WriteHeader(s.status)
		return
	}
	size := int64(len(s.data))
	start, end := int64(0), size-1
	code := http.StatusOK
	if rh := r.Header.Get("Range"); rh != "" {
		a, b, _ := strings.Cut(strings.TrimPrefix(rh, "bytes="), "-")
		start, _ = strconv.ParseInt(a, 10, 64)
		if b != "" {
			end, _ = strconv.ParseInt(b, 10, 64)
		}
		if end >= size {
			end = size - 1
		}
		code = http.StatusPartialContent
		w.Header().Set("Content-Range", fmt.Sprintf("bytes %d-%d/%d", start, end, size))
	}
	body := s.data[start : end+1]
	w.Header().Set("Content-Length", strconv.Itoa(len(body)))
	if s.name != "" {
		w.Header().Set("Content-Disposition", `attachment; filename="`+s.name+`"`)
	}
	w.WriteHeader(code)
	for off := 0; off < len(body); off += 32 << 10 {
		e := min(off+32<<10, len(body))
		if s.tail != nil && end == size-1 && e == len(body) {
			w.(http.Flusher).Flush()
			select {
			case <-r.Context().Done():
				return
			case <-s.tail:
			}
		}
		if _, err := w.Write(body[off:e]); err != nil {
			return
		}
		if nap := s.nap(); nap > 0 {
			w.(http.Flusher).Flush()
			select {
			case <-r.Context().Done():
				return
			case <-time.After(nap):
			}
		}
	}
}

// recorder 记录事件，方便测试等待某个状态。
type recorder struct {
	mu    sync.Mutex
	views map[string]TaskView
	gone  map[string]bool
}

func newRecorder() *recorder {
	return &recorder{views: map[string]TaskView{}, gone: map[string]bool{}}
}
func (r *recorder) TaskUpdated(v TaskView) { r.mu.Lock(); r.views[v.ID] = v; r.mu.Unlock() }
func (r *recorder) TaskRemoved(id string)  { r.mu.Lock(); r.gone[id] = true; r.mu.Unlock() }
func (r *recorder) Progress(Progress)      {}

func waitFor(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(30 * time.Second)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatalf("等待超时：%s", what)
}

func newManager(t *testing.T, dataDir, dlDir string, ev EventSink, tweak func(*config.Settings)) *Manager {
	t.Helper()
	def := config.Defaults(dlDir)
	def.ConnsPerTask = 4
	if tweak != nil {
		tweak(&def)
	}
	m, err := New(Options{DataDir: dataDir, Defaults: def, Events: ev})
	if err != nil {
		t.Fatal(err)
	}
	m.Register(direct.ProviderID, direct.New(m.Client()))
	m.Start()
	return m
}

func addURL(t *testing.T, m *Manager, url string) TaskView {
	t.Helper()
	src, name, err := direct.Encode(url)
	if err != nil {
		t.Fatal(err)
	}
	v, err := m.Add(AddRequest{Provider: direct.ProviderID, Source: src, Name: name, Size: -1})
	if err != nil {
		t.Fatal(err)
	}
	return v
}

func status(m *Manager, id string) Status {
	v, err := m.Get(id)
	if err != nil {
		return ""
	}
	return v.Status
}

func randBytes(n int) []byte {
	b := make([]byte, n)
	_, _ = rand.Read(b)
	return b
}

func sameFile(t *testing.T, path string, want []byte) {
	t.Helper()
	got, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if sha256.Sum256(got) != sha256.Sum256(want) {
		t.Fatalf("文件内容不一致：%s", path)
	}
}

func TestCompleteAndRename(t *testing.T) {
	fs := &fileServer{data: randBytes(3 << 20), name: "电影 合集.zip"}
	srv := httptest.NewServer(fs)
	defer srv.Close()
	dl := t.TempDir()
	m := newManager(t, t.TempDir(), dl, newRecorder(), nil)
	defer m.Close()

	v := addURL(t, m, srv.URL+"/some/path")
	waitFor(t, "下载完成", func() bool { return status(m, v.ID) == StatusCompleted })
	got, _ := m.Get(v.ID)
	if got.Name != "电影 合集.zip" || got.FilePath != filepath.Join(dl, "电影 合集.zip") {
		t.Fatalf("文件名不对：%+v", got)
	}
	sameFile(t, got.FilePath, fs.data)
	if _, err := os.Stat(got.FilePath + partialExt); !os.IsNotExist(err) {
		t.Fatal("临时文件应该已经被改名")
	}

	// 再下一次同一个文件：自动改名为 “电影 合集 (1).zip”
	v2 := addURL(t, m, srv.URL+"/some/path")
	waitFor(t, "第二次下载完成", func() bool { return status(m, v2.ID) == StatusCompleted })
	got2, _ := m.Get(v2.ID)
	if got2.Name != "电影 合集 (1).zip" {
		t.Fatalf("重名处理不对：%s", got2.Name)
	}
}

// 下载目录里有不属于任何任务的同名临时文件（上次崩溃、手动删了任务列表……）：
// 新任务以前会截断打开它；现在应该换一个名字，不碰那个文件。
func TestNewTaskDoesNotTruncateOrphanPartial(t *testing.T) {
	fs := &fileServer{data: randBytes(2 << 20)}
	srv := httptest.NewServer(fs)
	defer srv.Close()
	dl := t.TempDir()
	orphan := filepath.Join(dl, "a.bin"+partialExt)
	old := []byte("上次留下的分片，不能被覆盖")
	if err := os.WriteFile(orphan, old, 0o644); err != nil {
		t.Fatal(err)
	}
	m := newManager(t, t.TempDir(), dl, newRecorder(), nil)
	defer m.Close()

	v := addURL(t, m, srv.URL+"/a.bin")
	waitFor(t, "下载完成", func() bool { return status(m, v.ID) == StatusCompleted })
	got, _ := m.Get(v.ID)
	if got.Name != "a (1).bin" {
		t.Fatalf("应该避开遗留的临时文件，实际文件名：%s", got.Name)
	}
	sameFile(t, got.FilePath, fs.data)
	sameFile(t, orphan, old)
}

func TestPauseResume(t *testing.T) {
	// 引擎每条连接攒满 1MB（BufSize）才写盘、才计入进度：4 条连接 × 每条 1MB 时第一次有进度就已经下完了，
	// 暂停不到中间。文件要比 连接数 × 1MB 大得多，才能在下载中途暂停。
	fs := &fileServer{data: randBytes(16 << 20), slow: 10 * time.Millisecond}
	srv := httptest.NewServer(fs)
	defer srv.Close()
	m := newManager(t, t.TempDir(), t.TempDir(), newRecorder(), nil)
	defer m.Close()

	v := addURL(t, m, srv.URL+"/a.bin")
	waitFor(t, "开始有进度", func() bool { g, _ := m.Get(v.ID); return g.Downloaded > 256<<10 })
	if err := m.Pause(v.ID); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "已暂停", func() bool { return status(m, v.ID) == StatusPaused })
	paused, _ := m.Get(v.ID)
	if paused.Downloaded <= 0 || paused.Downloaded >= int64(len(fs.data)) {
		t.Fatalf("暂停时的进度不对：%d", paused.Downloaded)
	}
	fs.setSlow(0)
	if err := m.Resume(v.ID); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "下载完成", func() bool { return status(m, v.ID) == StatusCompleted })
	got, _ := m.Get(v.ID)
	sameFile(t, got.FilePath, fs.data)
}

func TestResumeAfterRestart(t *testing.T) {
	tail := make(chan struct{})
	fs := &fileServer{data: randBytes(4 << 20), tail: tail}
	srv := httptest.NewServer(fs)
	defer srv.Close()
	dataDir, dlDir := t.TempDir(), t.TempDir()

	m := newManager(t, dataDir, dlDir, newRecorder(), nil)
	defer m.Close()
	v := addURL(t, m, srv.URL+"/a.bin")
	waitFor(t, "开始有进度", func() bool { g, _ := m.Get(v.ID); return g.Downloaded > 256<<10 })
	g, _ := m.Get(v.ID)
	if g.Downloaded <= 0 || g.Downloaded >= int64(len(fs.data)) || g.Status != StatusRunning {
		t.Fatalf("关软件前应在下载中，实际 %s，已写 %d", g.Status, g.Downloaded)
	}
	m.Close() // 模拟关闭软件

	// 重新打开：任务应该还在，并且自动从断点继续
	close(tail)
	m2 := newManager(t, dataDir, dlDir, newRecorder(), nil)
	defer m2.Close()
	list := m2.List()
	if len(list) != 1 || list[0].ID != v.ID {
		t.Fatalf("重启后任务丢失：%+v", list)
	}
	waitFor(t, "重启后下载完成", func() bool { return status(m2, v.ID) == StatusCompleted })
	got, _ := m2.Get(v.ID)
	sameFile(t, got.FilePath, fs.data)
}

func TestRemoveDeletesPartialFile(t *testing.T) {
	// 4 路各攒满 1 MiB 才写盘。仅靠放慢服务端，第一次观察到进度时可能已经完成并改名。
	fs := &fileServer{data: randBytes(4 << 20), tail: make(chan struct{})}
	srv := httptest.NewServer(fs)
	defer srv.Close()
	rec := newRecorder()
	m := newManager(t, t.TempDir(), t.TempDir(), rec, nil)
	defer m.Close()

	v := addURL(t, m, srv.URL+"/a.bin")
	waitFor(t, "开始有进度", func() bool { g, _ := m.Get(v.ID); return g.Downloaded > 0 })
	g, _ := m.Get(v.ID)
	if g.Downloaded <= 0 || g.Downloaded >= int64(len(fs.data)) || g.Status != StatusRunning {
		t.Fatalf("移除前应在下载中，实际 %s，已写 %d", g.Status, g.Downloaded)
	}
	partial := g.FilePath + partialExt
	neighbor := g.FilePath + ".other" + partialExt
	other := []byte("another task")
	if err := os.WriteFile(neighbor, other, 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(partial); err != nil {
		t.Fatalf("下载中应该有临时文件：%v", err)
	}
	// TaskRemoved 只表示已从队列摘下。卡住文件操作，保证这次通知一定早于实际清理。
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	done := make(chan struct{})
	var report RemovalReport
	var removeErr error
	func() {
		m.filesMu.Lock()
		defer m.filesMu.Unlock()
		go func() {
			defer close(done)
			report, removeErr = m.RemoveManyWithReport(ctx, []string{v.ID}, false)
		}()
		waitFor(t, "任务被删除", func() bool { rec.mu.Lock(); defer rec.mu.Unlock(); return rec.gone[v.ID] })
		select {
		case <-done:
			t.Fatal("临时文件清理前不应返回移除结果")
		default:
		}
	}()
	select {
	case <-ctx.Done():
		t.Fatal("未等到临时文件清理结果")
	case <-done:
	}
	if removeErr != nil || report.Deleted != 1 || len(report.Items) != 1 ||
		report.Items[0].ID != v.ID || report.Items[0].Kind != "partial" || report.Items[0].Status != "deleted" {
		t.Fatalf("临时文件清理回执不符：%+v %v", report, removeErr)
	}
	if _, err := os.Stat(partial); !os.IsNotExist(err) {
		t.Fatal("临时文件应该被删除")
	}
	sameFile(t, neighbor, other)
	if len(m.List()) != 0 {
		t.Fatal("列表里不应该还有任务")
	}
}

func TestMaxConcurrent(t *testing.T) {
	fs := &fileServer{data: randBytes(1 << 20), slow: 5 * time.Millisecond}
	srv := httptest.NewServer(fs)
	defer srv.Close()
	m := newManager(t, t.TempDir(), t.TempDir(), newRecorder(), func(s *config.Settings) { s.MaxConcurrent = 1 })
	defer m.Close()

	var ids []string
	for i := 0; i < 3; i++ {
		ids = append(ids, addURL(t, m, fmt.Sprintf("%s/f%d.bin", srv.URL, i)).ID)
	}
	maxRunning := 0
	waitFor(t, "全部完成", func() bool {
		running, done := 0, 0
		for _, id := range ids {
			switch status(m, id) {
			case StatusRunning:
				running++
			case StatusCompleted:
				done++
			}
		}
		maxRunning = max(maxRunning, running)
		return done == 3
	})
	if maxRunning > 1 {
		t.Fatalf("同时下载数超过了设置：%d", maxRunning)
	}
}

func TestPermanentFailureNoAutoRetry(t *testing.T) {
	fs := &fileServer{status: http.StatusNotFound}
	srv := httptest.NewServer(fs)
	defer srv.Close()
	m := newManager(t, t.TempDir(), t.TempDir(), newRecorder(), nil)
	defer m.Close()

	v := addURL(t, m, srv.URL+"/missing.bin")
	waitFor(t, "任务失败", func() bool { return status(m, v.ID) == StatusFailed })
	got, _ := m.Get(v.ID)
	if got.RetryAt != 0 || got.Error == "" {
		t.Fatalf("404 不应该自动重试，且应有错误信息：%+v", got)
	}
}

// refuseLogin 是登录失效了的网盘：取下载地址、清理残留时都说失效。
type refuseLogin struct{ err error }

func (r refuseLogin) Resolve(context.Context, json.RawMessage, bool) (*engine.Source, error) {
	return nil, r.err
}
func (r refuseLogin) Sweep(context.Context, []json.RawMessage) error { return r.err }

// 没登录、登录失效造成的失败要标出来（界面据此给「登录」按钮），失效的还要告诉外壳；重试时标记要去掉
func TestNeedLogin(t *testing.T) {
	var mu sync.Mutex
	told := map[string]int{}
	dataDir := t.TempDir()
	m, err := New(Options{DataDir: dataDir, Defaults: config.Defaults(t.TempDir()), Events: newRecorder(),
		OnExpired: func(p string) { mu.Lock(); told[p]++; mu.Unlock() }})
	if err != nil {
		t.Fatal(err)
	}
	m.Register("gone", refuseLogin{engine.Permanent(fmt.Errorf("某网盘%w", account.ErrExpired))})
	m.Register("none", refuseLogin{engine.Permanent(account.NeedLogin(errors.New("先登录")))})
	m.Register("full", refuseLogin{engine.Permanent(errors.New("空间不够"))})
	m.Start()
	count := func(p string) int { mu.Lock(); defer mu.Unlock(); return told[p] }
	waitFor(t, "清理残留时发现登录失效", func() bool { return count("gone") == 1 })
	ids := map[string]string{}
	for _, p := range []string{"gone", "none", "full"} {
		v, err := m.Add(AddRequest{Provider: p, Source: json.RawMessage(`{}`), Name: p + ".bin", Size: 1})
		if err != nil {
			t.Fatal(err)
		}
		ids[p] = v.ID
	}
	for p, want := range map[string]bool{"gone": true, "none": true, "full": false} {
		waitFor(t, p+" 失败", func() bool { return status(m, ids[p]) == StatusFailed })
		v, _ := m.Get(ids[p])
		b, _ := json.Marshal(v)
		var wire map[string]any
		if err := json.Unmarshal(b, &wire); err != nil {
			t.Fatal(err)
		}
		if wire["code"] != map[string]string{"gone": "login_expired", "none": "login_required", "full": "other"}[p] {
			t.Errorf("%s code=%v", p, wire["code"])
		}
		if v.NeedLogin != want || v.Error == "" || v.RetryAt != 0 {
			t.Errorf("%s：%+v", p, v)
		}
	}
	waitFor(t, "下载失败时告诉外壳", func() bool { return count("gone") == 2 })
	if count("none")+count("full") != 0 {
		t.Errorf("只有失效的才要告诉外壳：%v", told)
	}
	m.Close()

	// 重新打开：标记还在；登录好了再试，成不成都不能留着旧标记
	m2 := newManager(t, dataDir, t.TempDir(), newRecorder(), nil)
	defer m2.Close()
	if v, _ := m2.Get(ids["none"]); !v.NeedLogin || v.Code != "login_required" {
		t.Error("重启以后还要知道是因为没登录")
	}
	m2.Register("none", refuseLogin{engine.Permanent(errors.New("别的错"))})
	if err := m2.Resume(ids["none"]); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "重试后失败", func() bool { v, _ := m2.Get(ids["none"]); return v.Error == "别的错" })
	if v, _ := m2.Get(ids["none"]); v.NeedLogin || v.Code != "other" {
		t.Error("这次不是登录的问题了")
	}
}

// deadDrive 是连不上的网盘：清理临时文件、扫残留都一直等，直到被取消。
type deadDrive struct{ asked chan string }

func (d deadDrive) Resolve(context.Context, json.RawMessage, bool) (*engine.Source, error) {
	return nil, engine.Permanent(errors.New("连不上"))
}
func (d deadDrive) wait(ctx context.Context, what string) error {
	d.asked <- what
	<-ctx.Done()
	return ctx.Err()
}
func (d deadDrive) Sweep(ctx context.Context, _ []json.RawMessage) error { return d.wait(ctx, "sweep") }
func (d deadDrive) Finish(ctx context.Context, _ json.RawMessage) error  { return d.wait(ctx, "finish") }

// 连不上网盘时退出软件：不能干等后台清理（以前要等 1～2 分钟，界面等不及会强行结束引擎）；没清完的留着，也不算一次失败
func TestCloseWhileDriveUnreachable(t *testing.T) {
	old := closeGrace
	closeGrace = 200 * time.Millisecond
	defer func() { closeGrace = old }()
	dataDir := t.TempDir()
	m, err := New(Options{DataDir: dataDir, Defaults: config.Defaults(t.TempDir()), Events: newRecorder()})
	if err != nil {
		t.Fatal(err)
	}
	d := deadDrive{asked: make(chan string, 8)}
	m.Register("dead", d)
	m.cleanups = []Cleanup{{Provider: "dead", Source: json.RawMessage(`{}`)}}
	m.Start()
	if a, b := <-d.asked, <-d.asked; a == b {
		t.Fatalf("启动时应该清理一次、扫一次残留：%s %s", a, b)
	}
	t0 := time.Now()
	m.Close()
	if took := time.Since(t0); took > 2*time.Second {
		t.Fatalf("退出用了 %v", took)
	}
	m2, err := New(Options{DataDir: dataDir, Defaults: config.Defaults(t.TempDir()), Events: newRecorder()})
	if err != nil {
		t.Fatal(err)
	}
	defer m2.Close()
	if len(m2.cleanups) != 1 || m2.cleanups[0].Tries != 0 {
		t.Fatalf("没清完的要留到下次：%+v", m2.cleanups)
	}
}

func TestSettingsPersist(t *testing.T) {
	dataDir := t.TempDir()
	m := newManager(t, dataDir, t.TempDir(), newRecorder(), nil)
	s := m.Settings()
	s.MaxConcurrent = 5
	s.SpeedLimitKB = 1024
	if _, err := m.UpdateSettings(s); err != nil {
		t.Fatal(err)
	}
	m.Close()
	m2 := newManager(t, dataDir, t.TempDir(), newRecorder(), nil)
	defer m2.Close()
	if got := m2.Settings(); got.MaxConcurrent != 5 || got.SpeedLimitKB != 1024 {
		t.Fatalf("设置没有保存：%+v", got)
	}
}
