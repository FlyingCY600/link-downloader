package torrent

import (
	"bytes"
	"context"
	"crypto/sha1"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/anacrolix/torrent"
	"github.com/anacrolix/torrent/bencode"
	"github.com/anacrolix/torrent/metainfo"
	"github.com/anacrolix/torrent/storage"
	"golang.org/x/time/rate"

	"pandl/internal/engine"
	"pandl/internal/queue"
	"pandl/internal/share"
)

func collisionInfo(paths ...[]string) metainfo.Info {
	return sizedCollisionInfo(4096, paths...)
}

func sizedCollisionInfo(fileSize int, paths ...[]string) metainfo.Info {
	info := metainfo.Info{Name: "sample", PieceLength: 16384}
	var payload []byte
	for i, path := range paths {
		info.Files = append(info.Files, metainfo.FileInfo{Path: path, Length: int64(fileSize)})
		payload = append(payload, bytes.Repeat([]byte{byte(i + 1)}, fileSize)...)
	}
	for len(payload) > 0 {
		n := min(len(payload), int(info.PieceLength))
		h := sha1.Sum(payload[:n])
		info.Pieces = append(info.Pieces, h[:]...)
		payload = payload[n:]
	}
	return info
}

func TestTorrentLayoutCollisions(t *testing.T) {
	info := collisionInfo(
		[]string{"a:b.txt"}, []string{"a?b.txt"}, []string{"a_b (1).txt"},
		[]string{"Folder"}, []string{"folder", "x"}, []string{"folder", "y"}, []string{"FOLDER", "x"},
		[]string{"a"}, []string{"a.PART"}, []string{"a.part", "file"},
		[]string{"b.part"}, []string{"B"}, []string{"same", "c"}, []string{"same"},
		[]string{"d:e", "item"}, []string{"d?e", "other"}, []string{"d:e", "other"},
		[]string{"CON"}, []string{"_con."}, []string{"..", "..", "z"},
		[]string{"x/y"}, []string{"x", "y"}, []string{"A_B.TXT "},
		[]string{"ab\x00cd"}, []string{"ab_cd"}, []string{"ø"}, []string{"Ø"},
		[]string{"COM¹"}, []string{"CONOUT$", "item"}, []string{"_conout$", "item"},
		[]string{strings.Repeat("块", 100) + ".txt"}, []string{strings.Repeat("块", 99) + ".txt"},
		[]string{"a_b (2).txt.part"}, []string{"a_b (3).txt", "z"},
	)
	_, rel := layout(&info, "first")
	_, again := layout(&info, "another")
	used := map[string]bool{}
	dirs := map[string]bool{}
	for i := range info.Files {
		p := rel(i)
		if !filepath.IsLocal(p) || p == "." || p != again(i) {
			t.Errorf("编号 %d 路径不安全或不稳定：%q / %q", i, p, again(i))
		}
		if len(filepath.Base(p)+".part") > 255 {
			t.Errorf("编号 %d 临时文件名超长", i)
		}
		key := strings.ToUpper(p)
		for _, claim := range []string{key, key + ".PART"} {
			if used[claim] || dirs[claim] {
				t.Errorf("编号 %d 文件或临时名重叠 %q", i, p)
			}
			used[claim] = true
		}
		for dir := filepath.Dir(key); dir != "."; dir = filepath.Dir(dir) {
			if used[dir] {
				t.Errorf("编号 %d 文件夹与文件重叠 %q", i, dir)
			}
			dirs[dir] = true
		}
	}
	if rel(0) != "a_b.txt" || rel(2) != "a_b (1).txt" || rel(21) != filepath.Join("x", "y") {
		t.Error("原来可用的名字被占用")
	}
	if rel(27) != "_COM¹" || rel(28) != filepath.Join("_CONOUT$", "item") || rel(1) != "a_b (4).txt" {
		t.Errorf("设备名或预留名称被占用：%q、%q、%q", rel(27), rel(28), rel(1))
	}
	for _, group := range [][3]int{{4, 5, 6}, {14, 16, 15}} {
		a, b, c := filepath.Dir(rel(group[0])), filepath.Dir(rel(group[1])), filepath.Dir(rel(group[2]))
		if a != b || strings.EqualFold(a, c) {
			t.Errorf("原文件夹被拆散或合并：%q %q %q", a, b, c)
		}
	}
}

func TestTorrentRepeatedPadding(t *testing.T) {
	info := collisionInfo([]string{".pad", "4096"}, []string{"movie.mp4"}, []string{".pad", "4096"})
	info.Files[0].Attr, info.Files[2].Attr = "p", "p"
	files := info.UpvertedFiles()
	index, err := indexFiles(files)
	if err != nil {
		t.Fatal(err)
	}
	_, rel := layout(&info, "")
	maker := filePathMaker(index, rel)
	for i := range files {
		if got := maker(storage.FilePathMakerOpts{File: &files[i]}); got != rel(i) {
			t.Fatalf("编号 %d 存储和任务清单不符，得到 %q，期望 %q", i, got, rel(i))
		}
	}
	if rel(0) == rel(2) {
		t.Fatal("填充文件仍复用一个路径")
	}
	files[2].Length++
	if _, err := indexFiles(files); err == nil {
		t.Error("不同长度的重复填充文件没有拒绝")
	}
}

func TestTorrentDuplicatePathRefused(t *testing.T) {
	info := collisionInfo([]string{"same"}, []string{"same"})
	mi := collisionMeta(t, info)
	m := testManager(t, nil)
	s := open(t, m, mi)
	raw, _ := json.Marshal(taskSource{IH: s.ih.HexString(), Files: []int{0}})
	if _, err := NewResolver(m).Resolve(context.Background(), raw, false); err == nil || !strings.Contains(err.Error(), "重复") {
		t.Fatalf("重复原始路径应在下发任务前说明原因，得到 %v", err)
	}
}

func TestTorrentInvalidOldSelection(t *testing.T) {
	for _, tc := range []struct {
		info metainfo.Info
		pick []int
	}{
		{collisionInfo([]string{"one"}), nil},
		{collisionInfo([]string{"one"}, []string{"two"}), []int{1, 1}},
		{collisionInfo(nil), []int{0}},
	} {
		m := testManager(t, nil)
		s := open(t, m, collisionMeta(t, tc.info))
		raw, _ := json.Marshal(taskSource{IH: s.ih.HexString(), Files: tc.pick})
		if _, err := NewResolver(m).Resolve(context.Background(), raw, false); err == nil {
			t.Errorf("不能为损坏的旧任务分配写入位置，文件 %v 选择 %v", tc.info.Files, tc.pick)
		}
	}
}

func collisionMeta(t *testing.T, info metainfo.Info) *metainfo.MetaInfo {
	t.Helper()
	ib, err := bencode.Marshal(info)
	if err != nil {
		t.Fatal(err)
	}
	return &metainfo.MetaInfo{InfoBytes: ib}
}

// 做种端按偏移量取自制文件，不依赖下载端路径算法，不把非法名称交给文件系统。
func collisionSeed(t *testing.T, info metainfo.Info, mi *metainfo.MetaInfo) *torrent.Client {
	t.Helper()
	dir := t.TempDir()
	for i, f := range info.UpvertedFiles() {
		if err := os.WriteFile(filepath.Join(dir, fmt.Sprint(f.TorrentOffset)), bytes.Repeat([]byte{byte(i + 1)}, int(f.Length)), 0600); err != nil {
			t.Fatal(err)
		}
	}
	cfg := torrent.NewDefaultClientConfig()
	cfg.DataDir = dir
	cfg.Seed = true
	cfg.NoDHT = true
	cfg.DisableTrackers = true
	cfg.NoDefaultPortForwarding = true
	cfg.DisableIPv6 = true
	cfg.ListenPort = 0
	cfg.ListenHost = func(string) string { return "127.0.0.1" }
	cfg.UploadRateLimiter = rate.NewLimiter(96<<10, 64<<10)
	cfg.DefaultStorage = storage.NewFileOpts(storage.NewFileClientOpts{
		ClientBaseDir: dir, DisableMmap: true,
		FilePathMaker: func(o storage.FilePathMakerOpts) string { return fmt.Sprint(o.File.TorrentOffset) },
	})
	cl, err := torrent.NewClient(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { cl.Close() })
	tt, err := cl.AddTorrent(mi)
	if err != nil {
		t.Fatal(err)
	}
	if err := tt.VerifyData(); err != nil || tt.BytesCompleted() != info.TotalLength() {
		t.Fatalf("自制种源校验失败：%v", err)
	}
	return cl
}

func TestTorrentMappedQueueReopen(t *testing.T) {
	const fileSize = 192 << 10
	info := sizedCollisionInfo(fileSize, []string{"clip?.bin"}, []string{"CLIP*.bin"})
	mi := collisionMeta(t, info)
	seeder := collisionSeed(t, info, mi)
	m := testManager(t, seeder)
	store, out := t.TempDir(), t.TempDir()
	// 旧任务占着原来的临时路径，且包含一件清理字符后与新任务同名的文件。
	legacy := filepath.Join(out, info.BestName()+".pandl", "clip_.bin")
	if err := os.MkdirAll(filepath.Dir(legacy), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(legacy, []byte("old task"), 0600); err != nil {
		t.Fatal(err)
	}
	q := localQueue(t, store, out, m)
	id := enqueueSeed(t, q, open(t, m, mi))
	waitSeed(t, q, id, queue.StatusRunning)
	if err := q.Pause(id); err != nil {
		t.Fatal(err)
	}
	waitSeed(t, q, id, queue.StatusPaused)
	q.Close()
	m.Close()
	checkSeedFile(t, legacy, []byte("old task"))
	// 重启队列和种子客户端，重新从元数据缓存生成映射。
	next := testManager(t, seeder)
	next.dir = m.dir
	reopened := localQueue(t, store, out, next)
	if err := reopened.Resume(id); err != nil {
		t.Fatal(err)
	}
	got := waitSeed(t, reopened, id, queue.StatusCompleted)
	if got.Verified != "BT 分块哈希" {
		t.Fatalf("重开后没有保留种子分块校验结果：%q", got.Verified)
	}
	_, rel := layout(&info, "")
	for i := range info.Files {
		checkSeedFile(t, filepath.Join(got.FilePath, rel(i)), bytes.Repeat([]byte{byte(i + 1)}, fileSize))
	}
	neighbor := filepath.Join(got.FilePath, "clip_ (2).bin")
	if err := os.WriteFile(neighbor, []byte("keep"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := reopened.RemoveMany(context.Background(), []string{id}, true); err != nil {
		t.Fatal(err)
	}
	checkSeedFile(t, neighbor, []byte("keep"))
	checkSeedFile(t, legacy, []byte("old task"))
	for i := range info.Files {
		if _, err := os.Lstat(filepath.Join(got.FilePath, rel(i))); !os.IsNotExist(err) {
			t.Fatalf("移除后仍有本任务的第 %d 件文件：%v", i, err)
		}
	}
}

func TestTorrentMappedFilesLocal(t *testing.T) {
	info := collisionInfo([]string{"a:b.txt"}, []string{"a?b.txt"}, []string{"A_B.txt"}, []string{"a_b.txt.part"},
		[]string{"sub"}, []string{"sub", "inside"}, []string{"x/y"}, []string{"x", "y"})
	mi := collisionMeta(t, info)
	seeder := collisionSeed(t, info, mi)
	_, rel := layout(&info, "")
	for _, sel := range [][]int{{0}, {1}, {2}, {0, 1, 2, 3, 4, 5, 6, 7}} {
		t.Run(fmt.Sprint(sel), func(t *testing.T) {
			m := testManager(t, seeder)
			s := open(t, m, mi)
			raw, _ := json.Marshal(taskSource{IH: s.ih.HexString(), Files: sel})
			ctx, cancel := context.WithTimeout(context.Background(), 12*time.Second)
			defer cancel()
			src, err := NewResolver(m).Resolve(ctx, raw, false)
			if err != nil {
				t.Fatal(err)
			}
			base := t.TempDir()
			dest := filepath.Join(base, "test.pandl")
			neighbor := filepath.Join(base, rel(0))
			if err := os.WriteFile(neighbor, []byte("keep"), 0600); err != nil {
				t.Fatal(err)
			}
			defer func() {
				if b, err := os.ReadFile(neighbor); err != nil || string(b) != "keep" {
					t.Error("对照文件被改动")
				}
			}()
			if err := src.Fetch(ctx, dest, func(engine.FetchProgress) {}); err != nil {
				t.Fatal(err)
			}
			if len(src.RelativeFiles) != len(sel) {
				t.Fatalf("任务输出清单不全：%v", src.RelativeFiles)
			}
			for j, i := range sel {
				if src.RelativeFiles[j] != rel(i) {
					t.Fatalf("编号 %d 交付清单与映射不一致", i)
				}
				if got, err := os.ReadFile(filepath.Join(dest, rel(i))); err != nil || !bytes.Equal(got, bytes.Repeat([]byte{byte(i + 1)}, 4096)) {
					t.Fatalf("编号 %d 文件 %q 内容不对：%v", i, rel(i), err)
				}
			}
			count := 0
			err = filepath.WalkDir(dest, func(_ string, d os.DirEntry, e error) error {
				if e == nil && !d.IsDir() {
					count++
				}
				return e
			})
			if err != nil || count != len(sel) {
				t.Fatalf("选中 %d 件，得到 %d 件，错误 %v", len(sel), count, err)
			}
		})
	}
}

func TestTorrentDirectoryIDRoundTrip(t *testing.T) {
	seen := map[string]bool{"": true}
	for _, parts := range [][]string{
		{""}, {"x"}, {"", "x"}, {"x/"}, {"x", ""}, {"x/y", "z"}, {"x", "y/z"}, {"x", "y", "z"},
		{"x/y", "a/b"}, {"x/y", "a", "b"}, {"\xff"}, {"\xfe"}, {"�"},
	} {
		id := ""
		for _, name := range parts {
			id = dirKey(id, name)
		}
		b, err := json.Marshal(id)
		var got string
		if err != nil || json.Unmarshal(b, &got) != nil || got != id || seen[got] {
			t.Fatalf("目录 %q 的 ID 重复或经 JSON 后改变：%q → %q", parts, id, got)
		}
		seen[got] = true
	}
}

func TestTorrentDirectorySelection(t *testing.T) {
	info := collisionInfo([]string{"a/b", "x.bin"}, []string{"a", "b", "x.bin"}, []string{"a%2Fb", "x.bin"})
	mi := collisionMeta(t, info)
	m := testManager(t, collisionSeed(t, info, mi))
	s := open(t, m, mi)
	ctx, cancel := context.WithTimeout(context.Background(), 12*time.Second)
	defer cancel()
	// 和两端一致，列表走 JSON，勾选整个目录后只用返回的目录 ID 展开。
	folder := func(parent, name string) string {
		t.Helper()
		list, err := s.List(ctx, parent)
		if err != nil {
			t.Fatal(err)
		}
		data, err := json.Marshal(list)
		if err != nil {
			t.Fatal(err)
		}
		var entries []share.Entry
		if err := json.Unmarshal(data, &entries); err != nil {
			t.Fatal(err)
		}
		for _, e := range entries {
			if e.IsDir && e.Name == name {
				return e.ID
			}
		}
		t.Fatalf("目录 %q 中缺少 %q", parent, name)
		return ""
	}
	flat := folder("", "a/b")
	if entries, err := s.List(ctx, flat); err != nil || len(entries) != 1 {
		t.Fatalf("只勾选单层目录 a/b 却展开了 %d 件：%v %v", len(entries), entries, err)
	}
	ids := []string{flat, folder(folder("", "a"), "b"), folder("", "a%2Fb")}
	if ids[1] != "d:a/b" || ids[2] != "d:a%2Fb" {
		t.Fatalf("正常目录 ID 被改动：%q", ids)
	}
	for i, id := range ids {
		files, err := s.List(ctx, id)
		if err != nil || len(files) != 1 || files[0].ID != fileID(i) {
			t.Fatalf("选中 %q 得到其他目录内容：%v %v", id, files, err)
		}
		_, _, raw, err := s.Bundle(files)
		if err != nil {
			t.Fatal(err)
		}
		src, err := NewResolver(m).Resolve(ctx, raw, false)
		if err != nil || len(src.RelativeFiles) != 1 {
			t.Fatalf("选中 %q 的下载清单错误：%v", id, err)
		}
		dest := t.TempDir()
		if err := src.Fetch(ctx, dest, func(engine.FetchProgress) {}); err != nil {
			t.Fatal(err)
		}
		checkSeedFile(t, filepath.Join(dest, src.RelativeFiles[0]), bytes.Repeat([]byte{byte(i + 1)}, 4096))
		if entries, err := os.ReadDir(dest); err != nil || len(entries) != 1 {
			t.Fatalf("下载 %q 后目录出现无关内容：%v %v", id, entries, err)
		}
	}
}
