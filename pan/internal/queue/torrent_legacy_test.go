package queue

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"sort"
	"strings"
	"sync"
	"testing"

	"pandl/internal/engine"
	"pandl/internal/fsutil"
	"pandl/internal/share"
)

// 以下记录和磁盘形态取自 2.9.0（fa17df1）实际运行结果：
//   - 单文件种子：数据在 X.pandl.part，任务记录 tracking=true、没有 outputs；
//     下载中被强杀时 status=running、downloaded=0。
//   - 多文件种子：数据在 X.pandl/<文件>.part，没勾选的相邻文件也有 <邻居>.part；
//     暂停后只登记勾选文件的 .part，首轮下载中被强杀则什么都没登记。

// upgradeBT 按 2.9.1 种子组件的落盘约定写文件：单文件写 path.part，验完改名为 path；
// 多文件直接写 path/rel。已有内容按前缀核对，模拟 BT 重验分块：对得上的留用，其余重下。
type upgradeBT struct {
	mu     sync.Mutex
	single []byte
	files  map[string][]byte // 勾选的文件，键用正斜杠
	others map[string]int64  // 种子里没勾选的文件及其长度
	kept   map[string]int    // 各文件续传时留用的字节数
}

func (r *upgradeBT) fill(ctx context.Context, path, rel string, want []byte) error {
	h, err := os.OpenFile(path, os.O_RDWR, 0)
	if err != nil {
		return engine.Permanent(err)
	}
	guard := engine.FetchGuard(ctx)
	if guard != nil && !guard.Accept(rel, h) {
		h.Close()
		return engine.Permanent(errors.New("种子临时文件已被替换，已停止写入"))
	}
	old, _ := io.ReadAll(h)
	keep := 0
	for keep < len(old) && keep < len(want) && old[keep] == want[keep] {
		keep++
	}
	r.mu.Lock()
	if r.kept == nil {
		r.kept = map[string]int{}
	}
	r.kept[rel] = keep
	r.mu.Unlock()
	if keep == len(want) && len(old) == len(want) {
		return h.Close()
	}
	if guard != nil {
		guard.BeginWrite(rel)
	}
	_, err = h.WriteAt(want[keep:], int64(keep))
	if err == nil {
		err = h.Truncate(int64(len(want)))
	}
	if e := h.Close(); err == nil {
		err = e
	}
	st, e := os.Lstat(path)
	if err != nil || e != nil {
		st = nil
	}
	if guard != nil {
		guard.Seal(rel, st)
	}
	return err
}

func (r *upgradeBT) Resolve(context.Context, json.RawMessage, bool) (*engine.Source, error) {
	var selected []string
	size := int64(len(r.single))
	for name, b := range r.files {
		selected = append(selected, filepath.FromSlash(name))
		size += int64(len(b))
	}
	sort.Strings(selected)
	var all []engine.SourceFile
	for _, rel := range selected {
		all = append(all, engine.SourceFile{Relative: rel, Size: int64(len(r.files[filepath.ToSlash(rel)]))})
	}
	for name, n := range r.others {
		all = append(all, engine.SourceFile{Relative: filepath.FromSlash(name), Size: n})
	}
	return &engine.Source{RelativeFiles: selected, AllFiles: all, Size: size, Fetch: func(ctx context.Context, path string, report func(engine.FetchProgress)) error {
		if len(selected) == 0 {
			if err := r.fill(ctx, path+".part", "", r.single); err != nil {
				return err
			}
			if err := fsutil.RenameNew(path+".part", path); err != nil {
				return engine.Permanent(err)
			}
		}
		for _, rel := range selected {
			if err := r.fill(ctx, filepath.Join(path, rel), rel, r.files[filepath.ToSlash(rel)]); err != nil {
				return err
			}
		}
		report(engine.FetchProgress{Done: size, Size: size, Received: size})
		return ctx.Err()
	}}, nil
}

func (r *upgradeBT) keptBytes(rel string) int {
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.kept[rel]
}

// 用旧版留下的 tasks.json 启动队列。
func upgradeManager(t *testing.T, dl string, bt *upgradeBT, tasks ...*Task) *Manager {
	t.Helper()
	dataDir := t.TempDir()
	raw, err := json.Marshal(struct {
		Tasks []*Task `json:"tasks"`
	}{tasks})
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dataDir, "tasks.json"), raw, 0600); err != nil {
		t.Fatal(err)
	}
	m, err := New(Options{DataDir: dataDir, Defaults: defaultsFor(dl), Events: newRecorder()})
	if err != nil {
		t.Fatal(err)
	}
	m.Register(share.Torrent, bt)
	m.Start()
	t.Cleanup(m.Close)
	return m
}

func put(t *testing.T, path string, data []byte) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
}

func settled(t *testing.T, m *Manager, id string) TaskView {
	t.Helper()
	waitFor(t, "任务结束", func() bool {
		s := status(m, id)
		return s == StatusCompleted || s == StatusFailed
	})
	v, _ := m.Get(id)
	return v
}

func gone(t *testing.T, path string) {
	t.Helper()
	if _, err := os.Lstat(path); !os.IsNotExist(err) {
		t.Fatalf("不应留下 %s（%v）", path, err)
	}
}

// 问题 A：2.9.0 暂停或被强杀的单文件种子，升级后要能接着下。
func TestLegacySingleTorrentResumesAfterUpgrade(t *testing.T) {
	for _, killed := range []bool{false, true} {
		name := "暂停后升级"
		if killed {
			name = "下载中被强杀后升级"
		}
		t.Run(name, func(t *testing.T) {
			dl := t.TempDir()
			data := randBytes(4096)
			final := filepath.Join(dl, "movie.mkv")
			put(t, final+partialExt+".part", data[:1500])
			// 同目录下用户自己的文件和别的任务的临时文件。
			put(t, filepath.Join(dl, "笔记.txt"), []byte("mine"))
			put(t, filepath.Join(dl, "other.mkv.pandl.part"), []byte("someone else"))
			old := &Task{ID: "bt1", Provider: share.Torrent, Source: json.RawMessage(`{}`), Name: "movie.mkv", SaveDir: dl,
				FilePath: final, Tracking: true, Size: int64(len(data)), Downloaded: 1500, Status: StatusPaused, State: engine.State{Size: -1}}
			if killed {
				old.Status, old.Downloaded = StatusRunning, 0
			}
			bt := &upgradeBT{single: data}
			m := upgradeManager(t, dl, bt, old)
			if !killed {
				if err := m.Resume(old.ID); err != nil {
					t.Fatal(err)
				}
			}
			v := settled(t, m, old.ID)
			if v.Status != StatusCompleted {
				t.Fatalf("旧任务没有续传下完：%s %s", v.Status, v.Error)
			}
			sameFile(t, final, data)
			if bt.keptBytes("") != 1500 {
				t.Fatalf("旧进度没有留用：%d", bt.keptBytes(""))
			}
			gone(t, final+partialExt+".part")
			gone(t, final+partialExt)
			sameFile(t, filepath.Join(dl, "笔记.txt"), []byte("mine"))
			sameFile(t, filepath.Join(dl, "other.mkv.pandl.part"), []byte("someone else"))
		})
	}
}

// 认领后按登记产物处理：暂停期间移除任务会带走这个 .part，不再留在目录里。
func TestLegacySingleTorrentPartIsRegistered(t *testing.T) {
	m := newManager(t, t.TempDir(), t.TempDir(), newRecorder(), nil)
	defer m.Close()
	v := &Task{ID: "bt1", FilePath: filepath.Join(t.TempDir(), "out"), Provider: share.Torrent, Tracking: true, Size: 20, Downloaded: 7}
	part := v.FilePath + partialExt + ".part"
	put(t, part, []byte("partial"))
	before, _ := identify(part, "", false)
	if err := m.prepareTorrent(context.Background(), v, nil, nil); err != nil {
		t.Fatalf("旧版留下的 .part 应当登记后继续：%v", err)
	}
	if len(v.Outputs) != 1 || v.Outputs[0] != before || !v.BTPart || v.workingPath() != part {
		t.Fatalf("登记不对：%+v btPart=%v", v.Outputs, v.BTPart)
	}
	sameFile(t, part, []byte("partial"))
	items := m.removeLocal(v, false, false)
	if len(items) != 1 || items[0].Status != "deleted" {
		t.Fatalf("移除结果 %+v", items)
	}
	gone(t, part)
}

func junction(t *testing.T, link, target string) {
	t.Helper()
	if runtime.GOOS != "windows" {
		t.Skip("目录联接只在 Windows 上测")
	}
	if out, err := exec.Command("cmd", "/c", "mklink", "/J", link, target).CombinedOutput(); err != nil {
		t.Skipf("无法创建目录联接：%v %s", err, out)
	}
}

func symlink(t *testing.T, target, link string) {
	t.Helper()
	if err := os.Symlink(target, link); err != nil {
		t.Skipf("本机不能创建符号链接：%v", err)
	}
}

// 只认「没有任何登记、X.pandl 不存在、X.pandl.part 是普通文件且不超过任务大小」这一种旧形态。
func TestLegacySingleTorrentRefusesUnconfirmedPart(t *testing.T) {
	cases := []struct {
		name  string
		setup func(t *testing.T, m *Manager, v *Task, part string) (keep string)
	}{
		{"换成了目录", func(t *testing.T, _ *Manager, _ *Task, part string) string {
			put(t, filepath.Join(part, "inner.txt"), []byte("user"))
			return filepath.Join(part, "inner.txt")
		}},
		{"换成了符号链接", func(t *testing.T, _ *Manager, v *Task, part string) string {
			target := filepath.Join(filepath.Dir(part), "用户文件.bin")
			put(t, target, []byte("user"))
			symlink(t, target, part)
			return target
		}},
		{"换成了目录联接", func(t *testing.T, _ *Manager, v *Task, part string) string {
			target := filepath.Join(filepath.Dir(part), "用户目录")
			put(t, filepath.Join(target, "inner.txt"), []byte("user"))
			junction(t, part, target)
			return filepath.Join(target, "inner.txt")
		}},
		{"比整个种子还大", func(t *testing.T, _ *Manager, v *Task, part string) string {
			put(t, part, []byte(strings.Repeat("u", int(v.Size)+1)))
			return ""
		}},
		{"任务大小未知", func(t *testing.T, _ *Manager, v *Task, part string) string {
			v.Size = -1
			put(t, part, []byte("user"))
			return part
		}},
		{"X.pandl 同时存在", func(t *testing.T, _ *Manager, v *Task, part string) string {
			put(t, part, []byte("user"))
			put(t, v.FilePath+partialExt, []byte("other"))
			return v.FilePath + partialExt
		}},
		{"路径属于另一个任务", func(t *testing.T, m *Manager, _ *Task, part string) string {
			put(t, part, []byte("user"))
			m.mu.Lock()
			m.tasks["done"] = &Task{ID: "done", FilePath: part, Status: StatusCompleted}
			m.mu.Unlock()
			return part
		}},
		{"记录声称已经登记过", func(t *testing.T, _ *Manager, v *Task, part string) string {
			v.BTPart = true
			put(t, part, []byte("user"))
			return part
		}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			m := newManager(t, t.TempDir(), t.TempDir(), newRecorder(), nil)
			defer m.Close()
			v := &Task{ID: "bt1", FilePath: filepath.Join(t.TempDir(), "out"), Provider: share.Torrent, Tracking: true, Size: 20, Downloaded: 7}
			part := v.FilePath + partialExt + ".part"
			keep := c.setup(t, m, v, part)
			var want []byte
			if keep != "" {
				want, _ = os.ReadFile(keep)
			}
			if err := m.prepareTorrent(context.Background(), v, nil, nil); err == nil {
				t.Fatal("归属无法确认时不得认领")
			}
			if len(v.Outputs) != 0 {
				t.Fatalf("不应留下登记：%+v", v.Outputs)
			}
			if _, err := os.Lstat(part); err != nil {
				t.Fatalf("原路径上的东西被动了：%v", err)
			}
			if keep != "" {
				sameFile(t, keep, want)
			}
		})
	}
}

// 问题 B：2.9.0 首轮下载中被强杀的多文件种子，勾选文件的旧 .part 没有登记。
// 升级后要接着这些 .part 下，不能另起新文件后在收尾时被旧 .part 卡住。
func TestLegacyFolderTorrentKilledResumesAfterUpgrade(t *testing.T) {
	dl := t.TempDir()
	a, b := randBytes(3000), randBytes(2000)
	final := filepath.Join(dl, "pack")
	root := final + partialExt
	put(t, filepath.Join(root, "a.bin.part"), a[:1200])
	put(t, filepath.Join(root, "sub", "b.bin.part"), b[:800])
	put(t, filepath.Join(dl, "笔记.txt"), []byte("mine"))
	old := &Task{ID: "bt1", Provider: share.Torrent, Source: json.RawMessage(`{}`), Name: "pack", SaveDir: dl, FilePath: final,
		Tracking: true, Size: 5000, Files: 2, Status: StatusRunning, State: engine.State{Size: -1}}
	bt := &upgradeBT{files: map[string][]byte{"a.bin": a, "sub/b.bin": b}}
	m := upgradeManager(t, dl, bt, old)
	v := settled(t, m, old.ID)
	if v.Status != StatusCompleted {
		t.Fatalf("旧任务没有下完：%s %s", v.Status, v.Error)
	}
	sameFile(t, filepath.Join(final, "a.bin"), a)
	sameFile(t, filepath.Join(final, "sub", "b.bin"), b)
	if bt.keptBytes("a.bin") != 1200 || bt.keptBytes(filepath.Join("sub", "b.bin")) != 800 {
		t.Fatalf("旧进度没有留用：%v", bt.kept)
	}
	gone(t, root)
	gone(t, filepath.Join(final, "a.bin.part"))
	gone(t, filepath.Join(final, "sub", "b.bin.part"))
	sameFile(t, filepath.Join(dl, "笔记.txt"), []byte("mine"))
}

// 2.9.0 暂停过的部分勾选种子：勾选的 3.bin.part 有登记，相邻文件的 .part 没有。
// 队列不知道没勾选的文件叫什么，无法确认这些是旧版残留，所以不动它们，
// 但报错必须指明是哪些文件；用户移走后重试即可完成，不重新下载。
func TestLegacyPartialTorrentNamesLeftovers(t *testing.T) {
	dl := t.TempDir()
	data := randBytes(3000)
	final := filepath.Join(dl, "pack")
	root := final + partialExt
	put(t, filepath.Join(root, "3.bin.part"), data[:1000])
	leftovers := map[string][]byte{
		"1.bin.part":                       []byte("edge of 1"),
		"2.nfo.part":                       []byte("nfo"),
		filepath.Join("sub", "4.bin.part"): []byte("edge of 4"),
	}
	for rel, b := range leftovers {
		put(t, filepath.Join(root, rel), b)
	}
	reg, ok := identify(root, "3.bin.part", false)
	if !ok {
		t.Fatal("旧件身份不可用")
	}
	old := &Task{ID: "bt1", Provider: share.Torrent, Source: json.RawMessage(`{}`), Name: "pack", SaveDir: dl, FilePath: final,
		Tracking: true, Outputs: []OutputFile{reg}, Size: 3000, Downloaded: 1000, Files: 1, Status: StatusPaused, State: engine.State{Size: -1}}
	bt := &upgradeBT{files: map[string][]byte{"3.bin": data}}
	m := upgradeManager(t, dl, bt, old)
	if err := m.Resume(old.ID); err != nil {
		t.Fatal(err)
	}
	v := settled(t, m, old.ID)
	if v.Status != StatusFailed {
		t.Fatalf("有无法确认归属的文件时不能整体交付：%s", v.Status)
	}
	for _, name := range []string{"pack.pandl", "1.bin.part", "2.nfo.part", "sub"} {
		if !strings.Contains(v.Error, name) {
			t.Fatalf("报错没有指明 %q：%s", name, v.Error)
		}
	}
	for rel, b := range leftovers {
		sameFile(t, filepath.Join(root, rel), b)
	}
	sameFile(t, filepath.Join(root, "3.bin"), data)
	// 用户按提示把这些东西移出去，再点重试。
	aside := t.TempDir()
	for _, name := range []string{"1.bin.part", "2.nfo.part", "sub"} {
		if err := os.Rename(filepath.Join(root, name), filepath.Join(aside, name)); err != nil {
			t.Fatal(err)
		}
	}
	if err := m.Resume(old.ID); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "移走后完成", func() bool { return status(m, old.ID) == StatusCompleted })
	sameFile(t, filepath.Join(final, "3.bin"), data)
	if bt.keptBytes("3.bin") != 3000 {
		t.Fatalf("重试时不应重新下载：%d", bt.keptBytes("3.bin"))
	}
	gone(t, root)
}

func TestTorrentTreeErrorListsEntries(t *testing.T) {
	root := filepath.Join(t.TempDir(), "pack.pandl")
	put(t, filepath.Join(root, "dir", "keep.bin"), []byte("mine"))
	keep, ok := identify(root, filepath.Join("dir", "keep.bin"), false)
	if !ok {
		t.Fatal("身份不可用")
	}
	if err := checkTorrentTree(root, []OutputFile{keep}); err != nil {
		t.Fatalf("只有登记产物时应当放行：%v", err)
	}
	// 遍历顺序：dir\stranger.txt、n01 … n12、zdir。只列前 10 项，陌生目录不往里走。
	extra := []string{filepath.Join("dir", "stranger.txt"), filepath.Join("zdir", "deep", "x")}
	for i := 1; i <= 12; i++ {
		extra = append(extra, fmt.Sprintf("n%02d.part", i))
	}
	for _, name := range extra {
		put(t, filepath.Join(root, name), []byte(name))
	}
	err := checkTorrentTree(root, []OutputFile{keep})
	if err == nil || !engine.IsPermanent(err) {
		t.Fatalf("应当拦下并且不自动重试：%v", err)
	}
	msg := err.Error()
	for _, name := range []string{"pack.pandl", "stranger.txt", "n01.part", "n09.part", "等"} {
		if !strings.Contains(msg, name) {
			t.Fatalf("报错没有列出 %q：%s", name, msg)
		}
	}
	for _, name := range []string{"keep.bin", "n10.part", "n12.part", "zdir"} {
		if strings.Contains(msg, name) {
			t.Fatalf("只列前几项，且不能把登记产物列进去（%q）：%s", name, msg)
		}
	}
	for _, name := range extra {
		sameFile(t, filepath.Join(root, name), []byte(name))
	}
	// 陌生目录列目录本身。
	only := filepath.Join(t.TempDir(), "p.pandl")
	put(t, filepath.Join(only, "keep.bin"), []byte("mine"))
	put(t, filepath.Join(only, "zdir", "deep", "x"), []byte("x"))
	keep, _ = identify(only, "keep.bin", false)
	err = checkTorrentTree(only, []OutputFile{keep})
	if err == nil || !strings.Contains(err.Error(), "zdir") || strings.Contains(err.Error(), "deep") || strings.Contains(err.Error(), "等") {
		t.Fatalf("陌生目录应当只列目录名：%v", err)
	}
}

// 多文件：对不上勾选文件名、被换成目录或链接、或同名成品已存在时，都不认领，原样保留并在收尾拦下。
func TestLegacyFolderTorrentRefusesUnconfirmedPart(t *testing.T) {
	cases := []struct {
		name  string
		setup func(t *testing.T, root string) (keep string)
		fails bool // 预留阶段就应当拒绝
	}{
		{"名字对不上勾选的文件", func(t *testing.T, root string) string {
			put(t, filepath.Join(root, "stranger.part"), []byte("user"))
			return filepath.Join(root, "stranger.part")
		}, false},
		{"旧 .part 换成了目录", func(t *testing.T, root string) string {
			put(t, filepath.Join(root, "a.bin.part", "inner.txt"), []byte("user"))
			return filepath.Join(root, "a.bin.part", "inner.txt")
		}, false},
		{"旧 .part 换成了符号链接", func(t *testing.T, root string) string {
			target := filepath.Join(filepath.Dir(root), "用户文件.bin")
			put(t, target, []byte("user"))
			if err := os.MkdirAll(root, 0755); err != nil {
				t.Fatal(err)
			}
			symlink(t, target, filepath.Join(root, "a.bin.part"))
			return target
		}, false},
		{"上级目录换成了目录联接", func(t *testing.T, root string) string {
			target := filepath.Join(filepath.Dir(root), "用户目录")
			put(t, filepath.Join(target, "b.bin.part"), []byte("user"))
			if err := os.MkdirAll(root, 0755); err != nil {
				t.Fatal(err)
			}
			junction(t, filepath.Join(root, "sub"), target)
			return filepath.Join(target, "b.bin.part")
		}, true},
		{"比整个种子还大", func(t *testing.T, root string) string {
			put(t, filepath.Join(root, "a.bin.part"), []byte(strings.Repeat("u", 21)))
			return filepath.Join(root, "a.bin.part")
		}, false},
		{"同名成品和 .part 都在", func(t *testing.T, root string) string {
			put(t, filepath.Join(root, "a.bin.part"), []byte("user part"))
			put(t, filepath.Join(root, "a.bin"), []byte("user"))
			return filepath.Join(root, "a.bin.part")
		}, true},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			m := newManager(t, t.TempDir(), t.TempDir(), newRecorder(), nil)
			defer m.Close()
			v := &Task{ID: "bt1", FilePath: filepath.Join(t.TempDir(), "pack"), Provider: share.Torrent, Tracking: true, Size: 20}
			root := v.FilePath + partialExt
			keep := c.setup(t, root)
			want, _ := os.ReadFile(keep)
			err := m.prepareTorrent(context.Background(), v, []string{"a.bin", filepath.Join("sub", "b.bin")}, nil)
			if c.fails {
				if err == nil {
					t.Fatal("归属无法确认时不得继续")
				}
			} else {
				if err != nil {
					t.Fatal(err)
				}
				for _, f := range v.Outputs {
					if now, ok := identify(root, f.Relative, false); !ok || now != f || now.Size != 0 {
						t.Fatalf("应当另建空文件，不能认领别的东西：%+v", f)
					}
				}
				if err := checkTorrentTree(root, v.Outputs); err == nil {
					t.Fatal("外来条目不能跟着成品目录一起交付")
				}
			}
			sameFile(t, keep, want)
		})
	}
}
