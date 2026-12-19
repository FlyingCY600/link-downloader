package queue

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"pandl/internal/engine"
	"pandl/internal/share"
)

// 2.9.0 部分勾选的种子在 X.pandl 里实际留下的东西（按真实运行结果）：
//   - 勾选文件：进行中的 <文件>.part，或下完后的 <文件>；
//   - 没勾选的相邻文件：只装着边界分块的 <邻居>.part；整个落在边界分块里的小文件
//     验完后被种子库改成不带 .part 的 <邻居>；零长度文件一开始就建成 <邻居>。
// 2.9.0 自己下完后会把没勾选文件的这两种名字都删掉。

var packOthers = map[string]int64{"0.empty": 0, "1.bin": 2048, "2.nfo": 100, "sub/4.bin": 2048, "sub/5.bin": 2048}

// 在 dl 下摆出 2.9.0 部分勾选（只勾 3.bin）留下的现场，返回任务记录。
func legacyPartial(t *testing.T, dl string, data []byte, killed bool) (*Task, map[string][]byte) {
	t.Helper()
	final := filepath.Join(dl, "pack")
	root := final + partialExt
	put(t, filepath.Join(root, "3.bin.part"), data[:1000])
	neighbors := map[string][]byte{
		"0.empty":                          {},
		"1.bin.part":                       []byte(strings.Repeat("1", 2048)),
		"2.nfo":                            []byte(strings.Repeat("n", 100)),
		filepath.Join("sub", "4.bin.part"): []byte("edge of 4"),
	}
	for rel, b := range neighbors {
		put(t, filepath.Join(root, rel), b)
	}
	old := &Task{ID: "bt1", Provider: share.Torrent, Source: json.RawMessage(`{}`), Name: "pack", SaveDir: dl, FilePath: final,
		Tracking: true, Size: int64(len(data)), Files: 1, Status: StatusRunning, State: engine.State{Size: -1}}
	if !killed {
		reg, ok := identify(root, "3.bin.part", false)
		if !ok {
			t.Fatal("旧件身份不可用")
		}
		old.Outputs, old.Downloaded, old.Status = []OutputFile{reg}, 1000, StatusPaused
	}
	return old, neighbors
}

func entries(t *testing.T, dir string) string {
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

// 问题二：部分勾选的旧任务升级后自己完成，不需要用户进临时目录删文件。
func TestLegacyPartialTorrentCompletesAfterUpgrade(t *testing.T) {
	for _, killed := range []bool{false, true} {
		name := "暂停后升级"
		if killed {
			name = "下载中被强杀后升级"
		}
		t.Run(name, func(t *testing.T) {
			dl := t.TempDir()
			data := randBytes(3000)
			old, _ := legacyPartial(t, dl, data, killed)
			// 用户自己的文件，和另一个目录里同名的 .part。
			put(t, filepath.Join(dl, "笔记.txt"), []byte("mine"))
			put(t, filepath.Join(dl, "other.pandl", "1.bin.part"), []byte("someone else"))
			bt := &upgradeBT{files: map[string][]byte{"3.bin": data}, others: packOthers}
			m := upgradeManager(t, dl, bt, old)
			if !killed {
				if err := m.Resume(old.ID); err != nil {
					t.Fatal(err)
				}
			}
			v := settled(t, m, old.ID)
			if v.Status != StatusCompleted {
				t.Fatalf("旧任务没有自己完成：%s %s", v.Status, v.Error)
			}
			sameFile(t, filepath.Join(old.FilePath, "3.bin"), data)
			if got := entries(t, old.FilePath); got != "3.bin" {
				t.Fatalf("成品目录里只应有勾选的文件：%s", got)
			}
			if bt.keptBytes("3.bin") != 1000 {
				t.Fatalf("旧进度没有留用：%d", bt.keptBytes("3.bin"))
			}
			gone(t, old.FilePath+partialExt)
			sameFile(t, filepath.Join(dl, "笔记.txt"), []byte("mine"))
			sameFile(t, filepath.Join(dl, "other.pandl", "1.bin.part"), []byte("someone else"))
			// 标记随任务记录存盘，重开后仍然有效；旧版读到这个字段会忽略。
			m.Close()
			saved, err := os.ReadFile(m.tasksPath())
			if err != nil || !strings.Contains(string(saved), `"legacyBT":true`) {
				t.Fatalf("旧版标记没有存盘：%v", err)
			}
		})
	}
}

// 变体 C：2.9.0 首轮下载中被强杀，有的勾选文件已经下完（不带 .part），任务记录里没有任何登记。
func TestLegacyFolderTorrentKilledWithFinishedFile(t *testing.T) {
	dl := t.TempDir()
	a, nfo, b := randBytes(3000), randBytes(100), randBytes(2000)
	final := filepath.Join(dl, "pack")
	root := final + partialExt
	put(t, filepath.Join(root, "0.empty"), nil)
	put(t, filepath.Join(root, "1.bin.part"), a[:1200])
	put(t, filepath.Join(root, "2.nfo"), nfo)
	put(t, filepath.Join(root, "sub", "5.bin.part"), b[:800])
	put(t, filepath.Join(dl, "笔记.txt"), []byte("mine"))
	old := &Task{ID: "bt1", Provider: share.Torrent, Source: json.RawMessage(`{}`), Name: "pack", SaveDir: dl, FilePath: final,
		Tracking: true, Size: 5100, Files: 4, Status: StatusRunning, State: engine.State{Size: -1}}
	bt := &upgradeBT{files: map[string][]byte{"0.empty": {}, "1.bin": a, "2.nfo": nfo, "sub/5.bin": b}}
	m := upgradeManager(t, dl, bt, old)
	v := settled(t, m, old.ID)
	if v.Status != StatusCompleted {
		t.Fatalf("旧任务没有下完：%s %s", v.Status, v.Error)
	}
	sameFile(t, filepath.Join(final, "0.empty"), nil)
	sameFile(t, filepath.Join(final, "1.bin"), a)
	sameFile(t, filepath.Join(final, "2.nfo"), nfo)
	sameFile(t, filepath.Join(final, "sub", "5.bin"), b)
	if bt.keptBytes("2.nfo") != 100 || bt.keptBytes("1.bin") != 1200 || bt.keptBytes(filepath.Join("sub", "5.bin")) != 800 {
		t.Fatalf("旧进度没有留用：%v", bt.kept)
	}
	if got := entries(t, final); got != "0.empty 1.bin 2.nfo sub sub/5.bin" {
		t.Fatalf("成品目录：%s", got)
	}
	gone(t, root)
	sameFile(t, filepath.Join(dl, "笔记.txt"), []byte("mine"))
}

// 变体 C 只认「没有任何登记、目录是任务自己的」这一种形态下、名字和大小都对得上的普通文件。
func TestLegacyFolderTorrentRefusesUnconfirmedFinishedFile(t *testing.T) {
	all := []engine.SourceFile{{Relative: "a.bin", Size: 10}, {Relative: filepath.Join("sub", "b.bin"), Size: 10}}
	cases := []struct {
		name  string
		all   []engine.SourceFile
		setup func(t *testing.T, m *Manager, v *Task, root string) (keep string)
	}{
		{"任务已有别的登记", all, func(t *testing.T, _ *Manager, v *Task, root string) string {
			put(t, filepath.Join(root, "a.bin"), []byte("user"))
			put(t, filepath.Join(root, "sub", "b.bin.part"), []byte("old"))
			reg, _ := identify(root, filepath.Join("sub", "b.bin.part"), false)
			v.Outputs = []OutputFile{reg}
			return filepath.Join(root, "a.bin")
		}},
		{"任务没有归属记录", all, func(t *testing.T, _ *Manager, v *Task, root string) string {
			v.Tracking = false
			put(t, filepath.Join(root, "a.bin"), []byte("user"))
			return filepath.Join(root, "a.bin")
		}},
		{"目录属于另一个任务", all, func(t *testing.T, m *Manager, _ *Task, root string) string {
			put(t, filepath.Join(root, "a.bin"), []byte("user"))
			m.mu.Lock()
			m.tasks["done"] = &Task{ID: "done", FilePath: root, Status: StatusCompleted}
			m.mu.Unlock()
			return filepath.Join(root, "a.bin")
		}},
		{"同名的是目录", all, func(t *testing.T, _ *Manager, _ *Task, root string) string {
			put(t, filepath.Join(root, "a.bin", "inner.txt"), []byte("user"))
			return filepath.Join(root, "a.bin", "inner.txt")
		}},
		{"同名的是符号链接", all, func(t *testing.T, _ *Manager, _ *Task, root string) string {
			target := filepath.Join(filepath.Dir(root), "用户文件.bin")
			put(t, target, []byte("user"))
			if err := os.MkdirAll(root, 0755); err != nil {
				t.Fatal(err)
			}
			symlink(t, target, filepath.Join(root, "a.bin"))
			return target
		}},
		{"上级目录是目录联接", all, func(t *testing.T, _ *Manager, _ *Task, root string) string {
			target := filepath.Join(filepath.Dir(root), "用户目录")
			put(t, filepath.Join(target, "b.bin"), []byte("user"))
			if err := os.MkdirAll(root, 0755); err != nil {
				t.Fatal(err)
			}
			junction(t, filepath.Join(root, "sub"), target)
			return filepath.Join(target, "b.bin")
		}},
		{"比种子里的这个文件还长", all, func(t *testing.T, _ *Manager, _ *Task, root string) string {
			put(t, filepath.Join(root, "a.bin"), []byte("eleven byte"))
			return filepath.Join(root, "a.bin")
		}},
		{"没有文件清单时比整个任务还大", nil, func(t *testing.T, _ *Manager, _ *Task, root string) string {
			put(t, filepath.Join(root, "a.bin"), []byte(strings.Repeat("u", 21)))
			return filepath.Join(root, "a.bin")
		}},
		{"同名成品和 .part 都在", all, func(t *testing.T, _ *Manager, _ *Task, root string) string {
			put(t, filepath.Join(root, "a.bin.part"), []byte("part"))
			put(t, filepath.Join(root, "a.bin"), []byte("user"))
			return filepath.Join(root, "a.bin")
		}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			m := newManager(t, t.TempDir(), t.TempDir(), newRecorder(), nil)
			defer m.Close()
			v := &Task{ID: "bt1", FilePath: filepath.Join(t.TempDir(), "pack"), Provider: share.Torrent, Tracking: true, Size: 20}
			root := v.FilePath + partialExt
			keep := c.setup(t, m, v, root)
			want, _ := os.ReadFile(keep)
			before := len(v.Outputs)
			if err := m.prepareTorrent(context.Background(), v, []string{"a.bin", filepath.Join("sub", "b.bin")}, c.all); err == nil {
				t.Fatal("归属无法确认时不得认领")
			}
			if len(v.Outputs) != before || v.LegacyBT {
				t.Fatalf("不应改动登记：%+v legacy=%v", v.Outputs, v.LegacyBT)
			}
			sameFile(t, keep, want)
		})
	}
}

// 只删名字、类型、大小都同「没勾选的种子文件」对得上的旧版残留；其余照旧拦下并列出名字。
func TestLegacyNeighborCleanupKeepsUnconfirmedEntries(t *testing.T) {
	cases := []struct {
		name   string
		native bool // 2.9.1 自己建的任务：没有旧版标记
		setup  func(t *testing.T, root string) (listed, keep string)
	}{
		{"名字对不上种子里的文件", false, func(t *testing.T, root string) (string, string) {
			put(t, filepath.Join(root, "stranger.part"), []byte("user"))
			return "stranger.part", filepath.Join(root, "stranger.part")
		}},
		{"名字对得上但没有 .part 且大小不符", false, func(t *testing.T, root string) (string, string) {
			put(t, filepath.Join(root, "2.nfo"), []byte("user wrote this"))
			return "2.nfo", filepath.Join(root, "2.nfo")
		}},
		{"名字对得上但比那个文件还长", false, func(t *testing.T, root string) (string, string) {
			put(t, filepath.Join(root, "1.bin.part"), []byte(strings.Repeat("u", 2049)))
			return "1.bin.part", filepath.Join(root, "1.bin.part")
		}},
		{"名字对得上但是目录", false, func(t *testing.T, root string) (string, string) {
			if err := os.Remove(filepath.Join(root, "1.bin.part")); err != nil {
				t.Fatal(err)
			}
			put(t, filepath.Join(root, "1.bin.part", "inner.txt"), []byte("user"))
			return "1.bin.part", filepath.Join(root, "1.bin.part", "inner.txt")
		}},
		{"名字对得上但是符号链接", false, func(t *testing.T, root string) (string, string) {
			target := filepath.Join(filepath.Dir(root), "用户文件.bin")
			put(t, target, []byte("user"))
			if err := os.Remove(filepath.Join(root, "1.bin.part")); err != nil {
				t.Fatal(err)
			}
			symlink(t, target, filepath.Join(root, "1.bin.part"))
			return "1.bin.part", target
		}},
		{"上级目录是目录联接", false, func(t *testing.T, root string) (string, string) {
			target := filepath.Join(filepath.Dir(root), "用户目录")
			put(t, filepath.Join(target, "5.bin.part"), []byte("user"))
			if err := os.RemoveAll(filepath.Join(root, "sub")); err != nil {
				t.Fatal(err)
			}
			junction(t, filepath.Join(root, "sub"), target)
			return "sub", filepath.Join(target, "5.bin.part")
		}},
		{"没有旧版标记的新任务", true, func(t *testing.T, root string) (string, string) {
			return "1.bin.part", filepath.Join(root, "1.bin.part")
		}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			dl := t.TempDir()
			data := randBytes(3000)
			old, _ := legacyPartial(t, dl, data, false)
			root := old.FilePath + partialExt
			if c.native {
				// 2.9.1 的登记形态：勾选文件直接叫 3.bin，目录里其余东西都不是它建的。
				if err := os.Rename(filepath.Join(root, "3.bin.part"), filepath.Join(root, "3.bin")); err != nil {
					t.Fatal(err)
				}
				reg, _ := identify(root, "3.bin", false)
				old.Outputs = []OutputFile{reg}
			}
			listed, keep := c.setup(t, root)
			want, _ := os.ReadFile(keep)
			bt := &upgradeBT{files: map[string][]byte{"3.bin": data}, others: packOthers}
			m := upgradeManager(t, dl, bt, old)
			if err := m.Resume(old.ID); err != nil {
				t.Fatal(err)
			}
			v := settled(t, m, old.ID)
			if v.Status != StatusFailed || !strings.Contains(v.Error, listed) {
				t.Fatalf("无法确认的条目应当拦下并列出 %q：%s %s", listed, v.Status, v.Error)
			}
			sameFile(t, keep, want)
			sameFile(t, filepath.Join(root, "3.bin"), data)
			// 对得上的旧残留照常清掉，报错里只剩无法确认的条目。
			if !c.native && strings.Contains(v.Error, "0.empty") {
				t.Fatalf("对得上的旧残留没有清理：%s", v.Error)
			}
			if c.native {
				for _, rel := range []string{"0.empty", "2.nfo", filepath.Join("sub", "4.bin.part")} {
					if _, err := os.Lstat(filepath.Join(root, rel)); err != nil {
						t.Fatalf("没有旧版标记的任务不应清理任何东西：%s %v", rel, err)
					}
				}
			}
		})
	}
}

// 现状说明：移除带旧版标记的任务时没有种子文件清单，只删登记过的文件；
// 没勾选文件的旧残留和所在目录原样留下，不在回执里。
func TestLegacyPartialTorrentRemovalKeepsNeighbors(t *testing.T) {
	dl := t.TempDir()
	old, neighbors := legacyPartial(t, dl, randBytes(3000), false)
	old.LegacyBT = true
	m := newManager(t, t.TempDir(), dl, newRecorder(), nil)
	defer m.Close()
	items := m.removeLocal(old, false, true)
	if len(items) != 1 || items[0].Status != "deleted" {
		t.Fatalf("回执 %+v", items)
	}
	root := old.FilePath + partialExt
	gone(t, filepath.Join(root, "3.bin.part"))
	for rel, b := range neighbors {
		sameFile(t, filepath.Join(root, rel), b)
	}
}
