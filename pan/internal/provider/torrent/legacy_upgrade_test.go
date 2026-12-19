package torrent

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"pandl/internal/engine"
	"pandl/internal/queue"
	"pandl/internal/share"
)

// 分块 64K：1.bin 的尾巴、2.nfo 和 3.bin 的开头同在一块；3.bin 的尾巴、4.txt 和 sub/5.bin 的开头同在一块。
func legacyPack() map[string][]byte {
	return map[string][]byte{
		"0.empty": {}, "1.bin": random(200 << 10), "2.nfo": random(100), "3.bin": random(900 << 10), "4.txt": random(50),
		"sub/5.bin": random(200 << 10), "sub/6.bin": random(200 << 10),
	}
}

func pickFiles(t *testing.T, s *session, want func(share.Entry) bool) []share.Entry {
	t.Helper()
	var sel []share.Entry
	var walk func(id string)
	walk = func(id string) {
		list, err := s.List(context.Background(), id)
		if err != nil {
			t.Fatal(err)
		}
		for _, e := range list {
			if e.IsDir {
				walk(e.ID)
			} else if want(e) {
				sel = append(sel, e)
			}
		}
	}
	walk("")
	return sel
}

func putLegacy(t *testing.T, path string, data []byte) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, data, 0644); err != nil {
		t.Fatal(err)
	}
}

// 2.9.0 下载中被强杀后留下的任务记录：status=running、tracking=true、没有任何登记、downloaded=0。
func killed290(t *testing.T, dataDir, out string, s *session, sel []share.Entry) {
	t.Helper()
	name, size, raw, err := s.Bundle(sel)
	if err != nil {
		t.Fatal(err)
	}
	task := &queue.Task{ID: "bt1", Provider: ProviderID, Source: raw, Name: name, SaveDir: out, FilePath: filepath.Join(out, name),
		Tracking: true, Size: size, Files: len(sel), Status: queue.StatusRunning, State: engine.State{Size: -1}}
	b, err := json.Marshal(struct {
		Tasks []*queue.Task `json:"tasks"`
	}{[]*queue.Task{task}})
	if err != nil {
		t.Fatal(err)
	}
	putLegacy(t, filepath.Join(dataDir, "tasks.json"), b)
}

func listTree(t *testing.T, dir string) string {
	t.Helper()
	var names []string
	_ = filepath.WalkDir(dir, func(p string, d os.DirEntry, err error) error {
		if err == nil && p != dir {
			rel, _ := filepath.Rel(dir, p)
			names = append(names, filepath.ToSlash(rel))
		}
		return nil
	})
	return strings.Join(names, " ")
}

func TestResolveListsAllFiles(t *testing.T) {
	files := legacyPack()
	mi, seeder := seed(t, t.TempDir(), "pack", files, 0)
	m := testManager(t, seeder)
	s := open(t, m, mi)
	_, _, raw, err := s.Bundle(pickFiles(t, s, func(e share.Entry) bool { return e.Name == "3.bin" }))
	if err != nil {
		t.Fatal(err)
	}
	src, err := NewResolver(m).Resolve(context.Background(), raw, false)
	if err != nil {
		t.Fatal(err)
	}
	if len(src.RelativeFiles) != 1 || src.RelativeFiles[0] != "3.bin" {
		t.Fatalf("勾选清单 %v", src.RelativeFiles)
	}
	got := map[string]int64{}
	for _, f := range src.AllFiles {
		got[filepath.ToSlash(f.Relative)] = f.Size
	}
	if len(got) != len(files) || len(src.AllFiles) != len(files) {
		t.Fatalf("应当给出种子里的全部文件：%v", src.AllFiles)
	}
	for name, b := range files {
		if n, ok := got[name]; !ok || n != int64(len(b)) {
			t.Fatalf("缺少 %s 或长度不对：%v", name, src.AllFiles)
		}
	}
	// 单文件种子没有目录，不需要清单。
	one, seeder1 := seed(t, t.TempDir(), "movie.mkv", map[string][]byte{"": random(70 << 10)}, 0)
	m1 := testManager(t, seeder1)
	s1 := open(t, m1, one)
	root, _ := s1.List(context.Background(), "")
	_, _, raw, err = s1.Bundle(root)
	if err != nil {
		t.Fatal(err)
	}
	if src, err = NewResolver(m1).Resolve(context.Background(), raw, false); err != nil || len(src.AllFiles) != 0 {
		t.Fatalf("单文件种子 %v %v", src, err)
	}
}

// 真实种子组件接手 2.9.0 部分勾选、下载中被强杀的现场：勾选的 3.bin 接着旧 .part 下，
// 没勾选文件的旧残留（.part、已验完的小文件、零长度文件）清掉后整体交付。
func TestUpgradeKilledPartialSelection(t *testing.T) {
	files := legacyPack()
	mi, seeder := seed(t, t.TempDir(), "pack", files, 0)
	m := testManager(t, seeder)
	s := open(t, m, mi)
	dataDir, out := t.TempDir(), t.TempDir()
	root := filepath.Join(out, "pack.pandl")
	edge := make([]byte, len(files["1.bin"]))
	copy(edge[196608:], files["1.bin"][196608:])
	putLegacy(t, filepath.Join(root, "0.empty"), nil)
	putLegacy(t, filepath.Join(root, "1.bin.part"), edge)
	putLegacy(t, filepath.Join(root, "2.nfo"), files["2.nfo"])
	putLegacy(t, filepath.Join(root, "3.bin.part"), files["3.bin"][:400<<10])
	putLegacy(t, filepath.Join(root, "4.txt.part"), files["4.txt"])
	putLegacy(t, filepath.Join(root, "sub", "5.bin.part"), files["sub/5.bin"][:53098])
	putLegacy(t, filepath.Join(out, "笔记.txt"), []byte("mine"))
	killed290(t, dataDir, out, s, pickFiles(t, s, func(e share.Entry) bool { return e.Name == "3.bin" }))
	q := localQueue(t, dataDir, out, m)
	v := waitSeed(t, q, "bt1", queue.StatusCompleted)
	checkSeedFile(t, filepath.Join(v.FilePath, "3.bin"), files["3.bin"])
	if got := listTree(t, out); got != "pack pack/3.bin 笔记.txt" {
		t.Fatalf("下载目录里应当只剩成品和用户文件：%s", got)
	}
	checkSeedFile(t, filepath.Join(out, "笔记.txt"), []byte("mine"))
}

// 全选、下载中被强杀：已下完的小文件不带 .part 也没有登记，同样要接着用。
func TestUpgradeKilledWithFinishedFiles(t *testing.T) {
	files := legacyPack()
	mi, seeder := seed(t, t.TempDir(), "pack", files, 0)
	m := testManager(t, seeder)
	s := open(t, m, mi)
	dataDir, out := t.TempDir(), t.TempDir()
	root := filepath.Join(out, "pack.pandl")
	putLegacy(t, filepath.Join(root, "0.empty"), nil)
	putLegacy(t, filepath.Join(root, "1.bin.part"), files["1.bin"][:128<<10])
	putLegacy(t, filepath.Join(root, "2.nfo"), files["2.nfo"])
	putLegacy(t, filepath.Join(root, "3.bin.part"), files["3.bin"][:300<<10])
	putLegacy(t, filepath.Join(root, "sub", "5.bin.part"), files["sub/5.bin"][:100<<10])
	killed290(t, dataDir, out, s, pickFiles(t, s, func(share.Entry) bool { return true }))
	q := localQueue(t, dataDir, out, m)
	v := waitSeed(t, q, "bt1", queue.StatusCompleted)
	for name, b := range files {
		checkSeedFile(t, filepath.Join(v.FilePath, filepath.FromSlash(name)), b)
	}
	if got := listTree(t, out); got != "pack pack/0.empty pack/1.bin pack/2.nfo pack/3.bin pack/4.txt pack/sub pack/sub/5.bin pack/sub/6.bin" {
		t.Fatalf("下载目录：%s", got)
	}
}
