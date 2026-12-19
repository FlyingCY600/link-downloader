package queue

import (
	"context"
	"os"
	"path/filepath"
	"testing"

	"pandl/internal/engine"
	"pandl/internal/share"
)

func TestTorrentReservationFailurePreservesNeighbors(t *testing.T) {
	m := newManager(t, t.TempDir(), t.TempDir(), newRecorder(), nil)
	defer m.Close()
	v := &Task{FilePath: filepath.Join(t.TempDir(), "out"), Provider: share.Torrent, Tracking: true}
	root := v.FilePath + partialExt
	if err := os.Mkdir(root, 0700); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"old.part", "occupied"} {
		if err := os.WriteFile(filepath.Join(root, name), []byte(name), 0600); err != nil {
			t.Fatal(err)
		}
	}
	old, ok := identify(root, "old.part", false)
	if !ok {
		t.Fatal("旧件身份不可用")
	}
	v.Outputs = []OutputFile{old}
	if err := m.prepareTorrent(context.Background(), v, []string{"old", "new", "occupied"}, nil); err == nil {
		t.Fatal("不得覆盖未登记的文件")
	}
	sameFile(t, filepath.Join(root, "occupied"), []byte("occupied"))
	sameFile(t, filepath.Join(root, "old.part"), []byte("old.part"))
	for _, name := range []string{"new", "old"} {
		if _, err := os.Lstat(filepath.Join(root, name)); !os.IsNotExist(err) {
			t.Fatal("预留失败后留下了文件", name)
		}
	}
	// 换个名字再试，旧 .part 的字节要保留给种子校验。
	if err := m.prepareTorrent(context.Background(), v, []string{"old", "new", "ok"}, nil); err != nil {
		t.Fatal(err)
	}
	sameFile(t, filepath.Join(root, "old"), []byte("old.part"))
	if err := checkTorrentTree(root, v.Outputs); err == nil {
		t.Fatal("不能把外来文件一起移到成品目录")
	}
	sameFile(t, filepath.Join(root, "occupied"), []byte("occupied"))
}

func TestTorrentPathClaimsBothWays(t *testing.T) {
	m := newManager(t, t.TempDir(), t.TempDir(), newRecorder(), nil)
	defer m.Close()
	dir := t.TempDir()
	for _, names := range [][2]string{{"x", "x.pandl.part"}, {"z.pandl.part", "z"}, {"a", "a.pandl"}, {"b.pandl", "b"}} {
		before := &Task{ID: "first", FilePath: filepath.Join(dir, names[0]), Provider: share.Torrent, Status: StatusPaused}
		m.mu.Lock()
		m.tasks[before.ID] = before
		m.mu.Unlock()
		after := &Task{ID: "second", SaveDir: dir, Name: names[1], Provider: share.Torrent}
		if err := m.preparePath(after, &engine.Source{}); err != nil {
			t.Fatal(err)
		}
		if after.Name == names[1] {
			t.Fatal("另一任务已登记但还没写入的路径发生冲突", names)
		}
	}
}

func TestTorrentChangedDuringFetchNotAdopted(t *testing.T) {
	m := newManager(t, t.TempDir(), t.TempDir(), newRecorder(), nil)
	defer m.Close()
	v := &Task{FilePath: filepath.Join(t.TempDir(), "out"), Provider: share.Torrent, Tracking: true}
	if err := m.prepareTorrent(context.Background(), v, []string{"a"}, nil); err != nil {
		t.Fatal(err)
	}
	p := filepath.Join(v.workingPath(), "a")
	if err := os.Rename(p, p+".saved"); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(p, []byte("other"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := m.recordTorrent(v, false, &engine.OutputGuard{}); err == nil {
		t.Fatal("错误认领替换件")
	}
	removeOutputs(v.workingPath(), v.Outputs)
	sameFile(t, p, []byte("other"))
}

// 模拟真实退出点：已经持久化预留记录，但系统在 Fetch 交回文件之前结束了进程。
func TestTorrentCrashUsesOnlyRecordedFile(t *testing.T) {
	m := newManager(t, t.TempDir(), t.TempDir(), newRecorder(), nil)
	defer m.Close()
	v := &Task{FilePath: filepath.Join(t.TempDir(), "out"), Provider: share.Torrent, Tracking: true, Crashes: 1}
	if err := m.prepareTorrent(context.Background(), v, nil, nil); err != nil {
		t.Fatal(err)
	}
	p := v.workingPath()
	if err := os.WriteFile(p, []byte("partial"), 0600); err != nil {
		t.Fatal(err)
	}
	src := &engine.Source{Size: 20}
	if err := m.preparePath(v, src); err != nil {
		t.Fatalf("同一个文件还需要交给 BT 重验：%v", err)
	}
	if err := os.Rename(p, p+".moved"); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(p, []byte("someone"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := m.preparePath(v, src); err == nil {
		t.Fatal("换入的文件不能交给 BT")
	}
	sameFile(t, p, []byte("someone"))
}
