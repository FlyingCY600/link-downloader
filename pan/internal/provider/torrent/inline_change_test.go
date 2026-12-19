package torrent

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"syscall"
	"testing"
	"time"

	"github.com/anacrolix/torrent"

	"pandl/internal/queue"
)

// 各文件恰好一块。首件验完后，还有其他文件在下，此时外部原地修改一个字节，
// 文件编号、路径和长度都不变。若系统允许修改，队列不能交付或删除这份改件。
func TestSeedEditedAfterPieceVerified(t *testing.T) {
	out := t.TempDir()
	files := make(map[string][]byte)
	for i := range 8 {
		files[fmt.Sprintf("piece-%d.bin", i)] = random(64 << 10)
	}
	mi, peer := seed(t, t.TempDir(), "bundle", files, 160<<10)
	m := testManager(t, peer)
	added := make(chan *torrent.Torrent, 1)
	m.testAdded = func(tt *torrent.Torrent) {
		added <- tt
		tt.AddClientPeer(peer)
	}
	q := localQueue(t, t.TempDir(), out, m)
	id := enqueueSeed(t, q, open(t, m, mi))
	var tt *torrent.Torrent
	select {
	case tt = <-added:
	case <-time.After(5 * time.Second):
		t.Fatal("种子没有启动")
	}
	var name string
	for deadline := time.Now().Add(8 * time.Second); name == ""; {
		if time.Now().After(deadline) {
			t.Fatal("没有等到首个已校验的文件")
		}
		for i, f := range tt.Files() {
			if tt.PieceState(i).Complete {
				name = f.DisplayPath()
				break
			}
		}
		if name == "" {
			time.Sleep(10 * time.Millisecond)
		}
	}
	if tt.Stats().PiecesComplete == len(files) || len(files[name]) == 0 {
		t.Fatal("没有在其他文件仍下载时找到已验文件")
	}

	path := filepath.Join(out, "bundle.pandl", name)
	edited := bytes.Clone(files[name])
	edited[0] ^= 1
	f, err := os.OpenFile(path, os.O_WRONLY, 0)
	if err == nil {
		_, err = f.WriteAt(edited[:1], 0)
		if closeErr := f.Close(); closeErr != nil {
			t.Fatal(closeErr)
		}
	}
	if err != nil {
		// Windows 共享冲突和文件锁分别返回 32 和 33。只有明确拒写才走此分支。
		locked := runtime.GOOS == "windows" && (errors.Is(err, syscall.Errno(32)) || errors.Is(err, syscall.Errno(33)))
		if !locked && !os.IsPermission(err) {
			t.Fatal(err)
		}
		v := waitSeed(t, q, id, queue.StatusCompleted)
		for rel, data := range files {
			checkSeedFile(t, filepath.Join(v.FilePath, rel), data)
		}
		return
	}

	// 确保只精确到秒的测试卷也能区分写入时间。
	if err := os.Chtimes(path, time.Now(), time.Now().Add(-time.Minute)); err != nil {
		t.Fatal(err)
	}
	for deadline := time.Now().Add(15 * time.Second); ; {
		v, err := q.Get(id)
		if err != nil {
			t.Fatal(err)
		}
		if v.Status == queue.StatusCompleted {
			t.Errorf("已验文件被原地修改后仍报成功，校验标记 %q", v.Verified)
			path = filepath.Join(v.FilePath, name)
			break
		}
		if v.Status == queue.StatusFailed || v.Status == queue.StatusPaused {
			if v.Verified != "" {
				t.Errorf("任务停止后仍标为校验通过 %q", v.Verified)
			}
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("任务未能停止，当前状态 %s", v.Status)
		}
		time.Sleep(15 * time.Millisecond)
	}
	checkSeedFile(t, path, edited)
	if err := q.RemoveMany(context.Background(), []string{id}, true); err != nil {
		t.Fatal(err)
	}
	checkSeedFile(t, path, edited)
}
