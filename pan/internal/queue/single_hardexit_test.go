package queue

import (
	"context"
	"os"
	"os/exec"
	"strings"
	"testing"
	"time"

	"pandl/internal/config"
)

// 借 TestHardExitBetweenSingleCheckpoints 的子进程造现场：进度存到 4 字节后，
// 同一个临时文件又写了 2 个字节，进程没来得及再存进度就被硬退出。
func hardExitScene(t *testing.T) (*Manager, *Task, string) {
	t.Helper()
	dir := t.TempDir()
	ctx, cancel := context.WithTimeout(context.Background(), 25*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, os.Args[0], "-test.run=^TestHardExitBetweenSingleCheckpoints$", "-test.timeout=20s")
	cmd.Env = append(os.Environ(), "PANDL_TEST_SINGLE_HARD_EXIT="+dir)
	if out, err := cmd.CombinedOutput(); cmd.ProcessState == nil || cmd.ProcessState.ExitCode() != 29 {
		t.Fatalf("硬退出测试进程异常：%v %s", err, out)
	}
	m, err := New(Options{DataDir: dir, Defaults: config.Defaults(dir)})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(m.Close)
	if len(m.order) != 1 {
		t.Fatal("重连后进度没有存盘")
	}
	saved := m.tasks[m.order[0]]
	if len(saved.Outputs) != 1 || len(saved.State.Segments) != 1 || saved.State.Segments[0].Done != 4 || saved.Crashes != 1 {
		t.Fatalf("未在已存四字节后退出：%+v", saved)
	}
	part := saved.workingPath()
	sameFile(t, part, []byte("abcdef\x00\x00\x00\x00"))
	after, ok := identify(part, "", false)
	if !ok || after.ID != saved.Outputs[0].ID {
		t.Fatal("无法定位子进程的临时文件")
	}
	if after == saved.Outputs[0] {
		t.Skip("这个文件系统的修改时间分不出存进度之后的写入")
	}
	return m, saved, part
}

// 平台给了整文件校验值：同一个临时文件从最后一次存下的进度接着下，不另起新文件。
func TestHardExitResumesFromCheckpointWhenVerifiable(t *testing.T) {
	m, saved, part := hardExitScene(t)
	final := saved.FilePath
	r := &singleSource{verify: true}
	m.Register("exit", r)
	m.Start()
	got := singleResult(t, m, saved.ID)
	if got.Status != StatusCompleted || got.Verified != "CRC64" {
		t.Fatalf("硬退出后没有续传完成：%s %s %s", got.Status, got.Error, got.Verified)
	}
	if r.start.Load() != 4 {
		t.Errorf("应从已存的 4 字节接着下，实际从 %d 开始", r.start.Load())
	}
	if got.FilePath != final || strings.Contains(got.Notice, "保留") {
		t.Errorf("不应另起新文件：%s，提示 %q", got.FilePath, got.Notice)
	}
	if _, err := os.Lstat(part); !os.IsNotExist(err) {
		t.Errorf("临时文件应已转为成品：%v", err)
	}
	sameFile(t, got.FilePath, []byte(singleGood))
}

// 进程退出期间临时文件的内容被动过：整文件校验拦下，坏件删除，不交付；重试后重新下完。
func TestHardExitTamperedFileIsDiscardedByVerify(t *testing.T) {
	m, saved, part := hardExitScene(t)
	final := saved.FilePath
	f, err := os.OpenFile(part, os.O_WRONLY, 0)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := f.WriteAt([]byte("X"), 0); err != nil {
		t.Fatal(err)
	}
	if err := f.Close(); err != nil {
		t.Fatal(err)
	}
	r := &singleSource{verify: true}
	m.Register("exit", r)
	m.Start()
	got := singleResult(t, m, saved.ID)
	if got.Status != StatusFailed || !strings.Contains(got.Error, "校验失败") {
		t.Fatalf("被动过的内容须报校验失败，实际 %s %s", got.Status, got.Error)
	}
	for _, p := range []string{part, final} {
		if _, err := os.Lstat(p); !os.IsNotExist(err) {
			t.Fatalf("坏件不应留下或交付：%s %v", p, err)
		}
	}
	if err := m.Resume(saved.ID); err != nil {
		t.Fatal(err)
	}
	got = singleResult(t, m, saved.ID)
	if got.Status != StatusCompleted || got.Verified != "CRC64" || r.start.Load() != 0 {
		t.Fatalf("坏件删除后应从头重下：%s %s 起点 %d", got.Status, got.Error, r.start.Load())
	}
	sameFile(t, got.FilePath, []byte(singleGood))
}

// 临时文件变短不是下载器自己写出来的：有校验值也照旧保留原件、另起新文件。
func TestHardExitShrunkFileStartsOver(t *testing.T) {
	m, saved, part := hardExitScene(t)
	if err := os.Truncate(part, 3); err != nil {
		t.Fatal(err)
	}
	r := &singleSource{verify: true}
	m.Register("exit", r)
	m.Start()
	got := singleResult(t, m, saved.ID)
	if got.Status != StatusCompleted || r.start.Load() != 0 || !strings.Contains(got.Notice, "保留") {
		t.Fatalf("变短的文件不能接着用：%s %s 起点 %d 提示 %q", got.Status, got.Error, r.start.Load(), got.Notice)
	}
	sameFile(t, part, []byte("abc"))
	sameFile(t, got.FilePath, []byte(singleGood))
}
