package torrent

import (
	"bytes"
	"context"
	"github.com/anacrolix/torrent"
	"github.com/anacrolix/torrent/metainfo"
	"os"
	"path/filepath"
	"testing"
	"time"

	"pandl/internal/config"
	"pandl/internal/engine"
	"pandl/internal/queue"
)

func localQueue(t *testing.T, dir, out string, m *Manager) *queue.Manager {
	t.Helper()
	settings := config.Defaults(out)
	settings.MaxAutoRetries = 0
	q, err := queue.New(queue.Options{DataDir: dir, Defaults: settings})
	if err != nil {
		t.Fatal(err)
	}
	q.Register(ProviderID, NewResolver(m))
	q.Start()
	t.Cleanup(q.Close)
	return q
}

func enqueueSeed(t *testing.T, q *queue.Manager, s *session) string {
	t.Helper()
	root, err := s.List(context.Background(), "")
	if err != nil {
		t.Fatal(err)
	}
	name, size, raw, err := s.Bundle(root)
	if err != nil {
		t.Fatal(err)
	}
	v, err := q.Add(queue.AddRequest{Provider: ProviderID, Source: raw, Name: name, Size: size, Files: len(root)})
	if err != nil {
		t.Fatal(err)
	}
	return v.ID
}

func waitSeed(t *testing.T, q *queue.Manager, id string, status queue.Status) queue.TaskView {
	t.Helper()
	deadline := time.Now().Add(15 * time.Second)
	for {
		v, err := q.Get(id)
		if err != nil {
			t.Fatal(err)
		}
		if v.Status == status && (status != queue.StatusRunning || v.Downloaded > 0) {
			return v
		}
		if v.Status == queue.StatusFailed || time.Now().After(deadline) {
			t.Fatalf("等待 %s，实际 %+v", status, v)
		}
		time.Sleep(15 * time.Millisecond)
	}
}

func checkSeedFile(t *testing.T, path string, want []byte) {
	t.Helper()
	if b, err := os.ReadFile(path); err != nil || !bytes.Equal(b, want) {
		t.Fatalf("文件 %s 内容不符，读到 %d，期望 %d，错误 %v", path, len(b), len(want), err)
	}
}

// 一份已经交付的成品名也可能刚好是下一任务使用的临时名。
func TestSeedDoesNotConsumeOtherTask(t *testing.T) {
	out := t.TempDir()
	a, b := random(128<<10), random(192<<10)
	mi1, seed1 := seed(t, t.TempDir(), "movie.bin.pandl.part", map[string][]byte{"": a}, 0)
	mi2, seed2 := seed(t, t.TempDir(), "movie.bin", map[string][]byte{"": b}, 0)
	m := testManager(t, seed1)
	q := localQueue(t, t.TempDir(), out, m)
	first := waitSeed(t, q, enqueueSeed(t, q, open(t, m, mi1)), queue.StatusCompleted)
	checkSeedFile(t, first.FilePath, a)
	m2 := testManager(t, seed2)
	q.Register(ProviderID, NewResolver(m2))
	second := waitSeed(t, q, enqueueSeed(t, q, open(t, m2, mi2)), queue.StatusCompleted)
	checkSeedFile(t, second.FilePath, b)
	checkSeedFile(t, first.FilePath, a)
	if err := q.RemoveMany(context.Background(), []string{second.ID}, true); err != nil {
		t.Fatal(err)
	}
	checkSeedFile(t, first.FilePath, a)
	if _, err := os.Lstat(second.FilePath); !os.IsNotExist(err) {
		t.Fatal("第二个任务的成品未移除")
	}
}

func TestSeedPausedSingleOwnership(t *testing.T) {
	for _, action := range []string{"remove", "resume", "replace"} {
		t.Run(action, func(t *testing.T) {
			out, store := t.TempDir(), t.TempDir()
			data := random(1 << 20)
			mi, peer := seed(t, t.TempDir(), "pause.bin", map[string][]byte{"": data}, 384<<10)
			m := testManager(t, peer)
			q := localQueue(t, store, out, m)
			id := enqueueSeed(t, q, open(t, m, mi))
			waitSeed(t, q, id, queue.StatusRunning)
			if err := q.Pause(id); err != nil {
				t.Fatal(err)
			}
			v := waitSeed(t, q, id, queue.StatusPaused)
			q.Close()
			part := v.FilePath + ".pandl.part"
			if st, err := os.Lstat(part); err != nil || st.Size() == 0 {
				t.Fatalf("暂停后没有临时数据：%v", err)
			}
			other := part + ".keep"
			if err := os.WriteFile(other, []byte("keep"), 0600); err != nil {
				t.Fatal(err)
			}
			if action == "replace" {
				if err := os.Rename(part, part+".saved"); err != nil {
					t.Fatal(err)
				}
				if err := os.WriteFile(part, []byte("user"), 0600); err != nil {
					t.Fatal(err)
				}
			}
			again := localQueue(t, store, out, m)
			if action != "remove" {
				if err := again.Resume(id); err != nil {
					t.Fatal(err)
				}
				if action == "replace" {
					waitSeed(t, again, id, queue.StatusFailed)
					checkSeedFile(t, part, []byte("user"))
				} else {
					got := waitSeed(t, again, id, queue.StatusCompleted)
					checkSeedFile(t, got.FilePath, data)
				}
			}
			if err := again.RemoveMany(context.Background(), []string{id}, true); err != nil {
				t.Fatal(err)
			}
			if action == "replace" {
				checkSeedFile(t, part, []byte("user"))
			} else if _, err := os.Lstat(part); !os.IsNotExist(err) {
				t.Fatal("遗留本任务的临时文件")
			}
			checkSeedFile(t, other, []byte("keep"))
		})
	}
}

// 边界分块会包含没选中文件的数据，不能因此接管或删除路径相同的外来文件。
func TestUnselectedUserFilesNeverTouched(t *testing.T) {
	a := random(125 << 10)
	mi, peer := seed(t, t.TempDir(), "bundle", map[string][]byte{"a.bin": a, "b.bin": random(30 << 10)}, 0)
	m := testManager(t, peer)
	s := open(t, m, mi)
	root, _ := s.List(context.Background(), "")
	_, _, raw, err := s.Bundle(root[:1])
	if err != nil {
		t.Fatal(err)
	}
	src, err := NewResolver(m).Resolve(context.Background(), raw, false)
	if err != nil {
		t.Fatal(err)
	}
	dest := t.TempDir()
	keep := []string{"b.bin", "b.bin.part", "notes"}
	for _, name := range keep {
		if err := os.WriteFile(filepath.Join(dest, name), []byte("mine"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	empty := filepath.Join(dest, "empty")
	if err := os.Mkdir(empty, 0700); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
	defer cancel()
	err = src.Fetch(ctx, dest, func(engine.FetchProgress) {})
	for _, name := range keep {
		checkSeedFile(t, filepath.Join(dest, name), []byte("mine"))
	}
	if _, err := os.Stat(empty); err != nil {
		t.Fatal("误删用户空目录")
	}
	if err != nil {
		t.Fatal(err)
	}
	checkSeedFile(t, filepath.Join(dest, "a.bin"), a)
}

func TestSpillDirectoryReplacedByFile(t *testing.T) {
	info := &metainfo.Info{Name: "bundle", PieceLength: 16 << 10, Files: []metainfo.FileInfo{
		{Path: []string{"a"}, Length: 300}, {Path: []string{"b"}, Length: 500},
	}}
	dest := filepath.Join(t.TempDir(), "bundle")
	_, rel := layout(info, dest)
	w, err := planWork(dest, info, []int{1}, rel)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(w.spill, w.spill+".saved"); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(w.spill, []byte("keep"), 0600); err != nil {
		t.Fatal(err)
	}
	w.cleanup()
	checkSeedFile(t, w.spill, []byte("keep"))
}

func TestSeedNeverRenamesReplacedPart(t *testing.T) {
	data := random(128 << 10)
	info := &metainfo.Info{Name: "single", Length: int64(len(data)), PieceLength: 64 << 10, Pieces: make([]byte, 40)}
	dest := filepath.Join(t.TempDir(), "single.pandl")
	part := dest + ".part"
	if err := os.WriteFile(part, data, 0600); err != nil {
		t.Fatal(err)
	}
	work, err := planWork(filepath.Dir(part), info, []int{0}, func(int) string { return filepath.Base(dest) })
	if err != nil {
		t.Fatal(err)
	}
	defer work.cleanup()
	other := random(len(data))
	if err := os.Rename(part, part+".saved"); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(part, other, 0600); err != nil {
		t.Fatal(err)
	}
	if err := work.finish(info, []int{0}, dest); err == nil {
		t.Fatal("替换件被移走")
	}
	checkSeedFile(t, part, other)
	checkSeedFile(t, part+".saved", data)
}

func TestSeedEmptyFileDelivered(t *testing.T) {
	data := random(64 << 10)
	mi, peer := seed(t, t.TempDir(), "bundle", map[string][]byte{"empty": {}, "data": data}, 0)
	m := testManager(t, peer)
	q := localQueue(t, t.TempDir(), t.TempDir(), m)
	v := waitSeed(t, q, enqueueSeed(t, q, open(t, m, mi)), queue.StatusCompleted)
	checkSeedFile(t, filepath.Join(v.FilePath, "empty"), nil)
	checkSeedFile(t, filepath.Join(v.FilePath, "data"), data)
}

func TestSeedEditedEmptyFilePreserved(t *testing.T) {
	mi, peer := seed(t, t.TempDir(), "bundle", map[string][]byte{"empty": {}, "data": random(64 << 10)}, 0)
	out := t.TempDir()
	m := testManager(t, peer)
	p := filepath.Join(out, "bundle.pandl", "empty")
	m.testAdded = func(tt *torrent.Torrent) {
		if err := os.WriteFile(p, []byte("keep"), 0600); err != nil {
			t.Error(err)
		}
		tt.AddClientPeer(peer)
	}
	q := localQueue(t, t.TempDir(), out, m)
	v := waitSeed(t, q, enqueueSeed(t, q, open(t, m, mi)), queue.StatusFailed)
	checkSeedFile(t, p, []byte("keep"))
	if err := q.RemoveMany(context.Background(), []string{v.ID}, true); err != nil {
		t.Fatal(err)
	}
	checkSeedFile(t, p, []byte("keep"))
}

func TestClosedWritersRefuseLateChunks(t *testing.T) {
	path := filepath.Join(t.TempDir(), "x")
	if err := os.WriteFile(path, []byte("keep"), 0600); err != nil {
		t.Fatal(err)
	}
	info := metainfo.Info{Name: "x", PieceLength: 4, Length: 4}
	work := &workFiles{single: true, root: filepath.Dir(path), names: []string{"x"}}
	w := &fileWriters{work: work, index: info.FileSegmentsIndex(), open: make(map[int]*os.File)}
	if err := w.close(); err != nil {
		t.Fatal(err)
	}
	p := &checkedPiece{writers: w}
	if _, err := p.WriteAt([]byte("late"), 0); err == nil {
		t.Error("已关闭的任务重新打开文件")
	}
	w.close()
	checkSeedFile(t, path, []byte("keep"))
}

func TestSeedReplacementBeforePeerKeepsOriginal(t *testing.T) {
	data := random(128 << 10)
	mi, peer := seed(t, t.TempDir(), "peer.bin", map[string][]byte{"": data}, 0)
	out := t.TempDir()
	m := testManager(t, peer)
	part := filepath.Join(out, "peer.bin.pandl.part")
	other := random(len(data))
	m.testAdded = func(tt *torrent.Torrent) {
		if err := os.Rename(part, part+".saved"); err != nil {
			t.Error(err)
			return
		}
		if err := os.WriteFile(part, other, 0600); err != nil {
			t.Error(err)
			return
		}
		tt.AddClientPeer(peer)
	}
	q := localQueue(t, t.TempDir(), out, m)
	v := waitSeed(t, q, enqueueSeed(t, q, open(t, m, mi)), queue.StatusFailed)
	if err := q.RemoveMany(context.Background(), []string{v.ID}, true); err != nil {
		t.Fatal(err)
	}
	checkSeedFile(t, part, other)
	checkSeedFile(t, part+".saved", nil)
}
