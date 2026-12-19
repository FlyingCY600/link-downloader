package torrent

import (
	"bytes"
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/anacrolix/torrent"
	"github.com/anacrolix/torrent/bencode"
	"github.com/anacrolix/torrent/merkle"
	"github.com/anacrolix/torrent/metainfo"
	infohash_v2 "github.com/anacrolix/torrent/types/infohash-v2"

	"pandl/internal/engine"
	"pandl/internal/share"
)

// v2Torrent 做一个只有 v2 的种子（BEP 52），文件写在 parent\<名字>\ 下。
func v2Torrent(t *testing.T, parent, name string, files map[string][]byte) *metainfo.MetaInfo {
	t.Helper()
	const piece = 64 << 10
	info := metainfo.Info{Name: name, PieceLength: piece, MetaVersion: 2, FileTree: metainfo.FileTree{Dir: map[string]metainfo.FileTree{}}}
	layers := map[string]string{}
	for rel, data := range files {
		p := filepath.Join(parent, name, filepath.FromSlash(rel))
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, data, 0o644); err != nil {
			t.Fatal(err)
		}
		var pieces [][32]byte
		for i := 0; i < len(data); i += piece {
			h := merkle.NewHash()
			_, _ = h.Write(data[i:min(i+piece, len(data))])
			var sum [32]byte
			if len(data) > piece {
				copy(sum[:], h.SumMinLength(nil, piece))
			} else {
				copy(sum[:], h.Sum(nil))
			}
			pieces = append(pieces, sum)
		}
		root := pieces[0]
		if len(pieces) > 1 {
			layer := ""
			for _, s := range pieces {
				layer += string(s[:])
			}
			zero := merkle.NewHash() // 凑够 2 的整数次幂：一整块全是零的叶子
			var pad [32]byte
			copy(pad[:], zero.SumMinLength(nil, piece))
			root = merkle.RootWithPadHash(pieces, pad)
			layers[string(root[:])] = layer
		}
		node := info.FileTree
		parts := strings.Split(rel, "/")
		for _, d := range parts[:len(parts)-1] {
			if _, ok := node.Dir[d]; !ok {
				node.Dir[d] = metainfo.FileTree{Dir: map[string]metainfo.FileTree{}}
			}
			node = node.Dir[d]
		}
		node.Dir[parts[len(parts)-1]] = metainfo.FileTree{File: metainfo.FileTreeFile{Length: int64(len(data)), PiecesRoot: string(root[:])}}
	}
	ib, err := bencode.Marshal(&info) // 传指针：文件树的编码方法挂在指针上
	if err != nil {
		t.Fatal(err)
	}
	return &metainfo.MetaInfo{InfoBytes: ib, PieceLayers: layers}
}

// 只有 v2 的磁力链接：从别的用户那里拿种子信息，只下勾选的文件，内容对。
func TestV2Magnet(t *testing.T) {
	files := map[string][]byte{"a.bin": random(500 << 10), "sub/b.bin": random(200 << 10), "小.txt": random(3 << 10)}
	parent := t.TempDir()
	mi := v2Torrent(t, parent, "新版种子", files)
	seeder := seedInfo(t, parent, mi, 0)
	m := testManager(t, seeder)
	h := infohash_v2.HashBytes(mi.InfoBytes)
	uri := "magnet:?xt=urn:btmh:1220" + h.HexString() + "&dn=x"
	links := share.Detect("看这个 " + uri + " 哈").Shares
	if len(links) != 1 || links[0].ID != h.HexString()[:40] || links[0].Extra["kind"] != "magnet" {
		t.Fatalf("没认出来：%+v", links)
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	sess, err := NewProvider(m).Open(ctx, links[0], "")
	if err != nil {
		t.Fatal(err)
	}
	s := sess.(*session)
	root, _ := s.List(ctx, "")
	if s.Title() != "新版种子" || len(root) != 3 || !root[0].IsDir || root[0].Name != "sub" {
		t.Fatalf("目录不对：%q %+v", s.Title(), root)
	}
	var pick []share.Entry
	for _, e := range root {
		if !e.IsDir {
			pick = append(pick, e)
		}
	}
	_, size, raw, err := s.Bundle(pick)
	if err != nil || size != int64(len(files["a.bin"])+len(files["小.txt"])) {
		t.Fatalf("Bundle：%d %v", size, err)
	}
	src, err := NewResolver(m).Resolve(ctx, raw, false)
	if err != nil {
		t.Fatal(err)
	}
	dest := filepath.Join(t.TempDir(), "新版种子.pandl")
	if err := src.Fetch(ctx, dest, func(engine.FetchProgress) {}); err != nil {
		t.Fatal(err)
	}
	for _, rel := range []string{"a.bin", "小.txt"} {
		got, err := os.ReadFile(filepath.Join(dest, rel))
		if err != nil || !bytes.Equal(got, files[rel]) {
			t.Fatalf("%s 内容不对：%v", rel, err)
		}
	}
	if left, _ := os.ReadDir(dest); len(left) != 2 {
		t.Fatalf("下载文件夹里应该只有勾选的两个文件，实际 %d 个", len(left))
	}
}

// 只有一个文件的 v2 种子：直接就是那个文件，不套文件夹。
func TestV2SingleFile(t *testing.T) {
	data := random(300 << 10)
	parent := t.TempDir()
	mi := v2Torrent(t, parent, "电影.mkv", map[string][]byte{"电影.mkv": data})
	info, err := mi.UnmarshalInfo()
	if err != nil || !single(&info) {
		t.Fatalf("应该算单文件种子：%v", err)
	}
	// 单文件种子的数据就在 parent\电影.mkv（不在同名文件夹里）
	if err := os.Rename(filepath.Join(parent, "电影.mkv", "电影.mkv"), filepath.Join(parent, "x")); err != nil {
		t.Fatal(err)
	}
	if base, rel := layout(&info, `C:\下载\电影.mkv.pandl`); filepath.Join(base, rel(0)) != filepath.Clean(`C:\下载\电影.mkv.pandl`) {
		t.Fatalf("写到了 %s", filepath.Join(base, rel(0)))
	}
	s := open(t, testManager(t, nil), mi)
	if root, _ := s.List(context.Background(), ""); len(root) != 1 || root[0].IsDir || root[0].Name != "电影.mkv" {
		t.Fatalf("列表 %+v", root)
	}
}

// 连上的用户手里没有数据（大家都在等做种的人）：说清楚，不要一直显示「等对方发送数据」。
func TestPeersWithoutData(t *testing.T) {
	mi, _ := seed(t, t.TempDir(), "没人做种.bin", map[string][]byte{"": random(400 << 10)}, 0)
	cfg := torrent.NewDefaultClientConfig() // 另一个也在等数据的用户
	cfg.DataDir = t.TempDir()
	cfg.NoDefaultPortForwarding = true
	cfg.NoDHT, cfg.DisableTrackers, cfg.DisableIPv6, cfg.ListenPort = true, true, true, 0
	cfg.ListenHost = func(string) string { return "127.0.0.1" }
	empty, err := torrent.NewClient(cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer empty.Close()
	et, err := empty.AddTorrent(mi)
	if err != nil {
		t.Fatal(err)
	}
	<-et.GotInfo()
	et.DownloadAll()
	m := testManager(t, empty)
	s := open(t, m, mi)
	root, _ := s.List(context.Background(), "")
	_, _, raw, _ := s.Bundle(root)
	src, err := NewResolver(m).Resolve(context.Background(), raw, false)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 40*time.Second)
	defer cancel()
	ctx = engine.WithPhaseReporter(ctx, func(p string) {
		t.Log(p)
		if p == "连上了 1 个用户，但他们手里都没有这个文件的数据（做种的人太少）" {
			cancel()
		}
	})
	if err := src.Fetch(ctx, filepath.Join(t.TempDir(), "x.pandl"), func(engine.FetchProgress) {}); !errors.Is(err, context.Canceled) {
		t.Fatalf("没有等到那句提示：%v", err)
	}
}

func TestTrackerList(t *testing.T) {
	var n atomic.Int32 // 两个列表是同时取的
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n.Add(1)
		_, _ = w.Write([]byte("udp://a.example:1/announce\r\n\r\nhttp://b.example/announce\nwss://c.example\n乱七八糟\nudp://a.example:1/announce\n"))
	}))
	defer srv.Close()
	old := trackerLists
	trackerLists = [][]string{{"http://127.0.0.1:1/坏的"}, {srv.URL + "/1", srv.URL + "/2"}} // 第一组取不到，用第二组
	defer func() { trackerLists = old }()
	m := New(t.TempDir(), srv.Client())
	if err := os.MkdirAll(m.dir, 0o755); err != nil {
		t.Fatal(err)
	}
	if list, stale := m.trackers(); !stale || !slices.Equal(list, extraTrackers) {
		t.Fatalf("还没取过：应该用内置的 %v %v", list, stale)
	}
	if got := m.fetchTrackers(context.Background()); !slices.Equal(got, []string{"udp://a.example:1/announce", "http://b.example/announce"}) || n.Load() != 2 {
		t.Fatalf("取到 %v（请求 %d 次）", got, n.Load())
	}
	list, stale := m.trackers()
	if stale || len(list) != 2+len(extraTrackers) || list[0] != "udp://a.example:1/announce" {
		t.Fatalf("存下来的不对：%v %v", list, stale)
	}
	yesterday := time.Now().Add(-25 * time.Hour)
	if err := os.Chtimes(m.trackerPath(), yesterday, yesterday); err != nil {
		t.Fatal(err)
	}
	if list, stale := m.trackers(); !stale || len(list) == 0 {
		t.Fatal("过了一天应该重新取，同时旧的先用着")
	}
}

// 私有种子（PT 站）：不能加公开 Tracker。
func TestPrivateTorrentTrackers(t *testing.T) {
	for _, private := range []bool{false, true} {
		parent := t.TempDir()
		mi, seeder := seed(t, parent, "pt.bin", map[string][]byte{"": random(100 << 10)}, 0)
		if private {
			info, _ := mi.UnmarshalInfo()
			info.Private = &private
			mi.InfoBytes, _ = bencode.Marshal(info)
			seeder = seedInfo(t, parent, mi, 0)
			mi.Announce = "http://127.0.0.1:1/announce" // 自带地址，测试关闭 Tracker
		}
		m := testManager(t, nil)
		m.noTrackers = false
		if err := os.MkdirAll(m.dir, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(m.trackerPath(), []byte("udp://a.example:1/announce\n"), 0o644); err != nil { // 刚取过：不会再上网取
			t.Fatal(err)
		}
		var added *torrent.Torrent
		m.testAdded = func(tt *torrent.Torrent) { added = tt; tt.AddClientPeer(seeder) }
		s := open(t, m, mi)
		root, _ := s.List(context.Background(), "")
		_, _, raw, _ := s.Bundle(root)
		src, err := NewResolver(m).Resolve(context.Background(), raw, false)
		if err != nil {
			t.Fatal(err)
		}
		ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
		count := 0
		err = src.Fetch(ctx, filepath.Join(t.TempDir(), "pt.pandl"), func(engine.FetchProgress) {
			got := added.Metainfo()
			count = 0
			for _, tier := range got.AnnounceList {
				count += len(tier)
			}
		})
		cancel()
		if err != nil {
			t.Fatal(err)
		}
		if want := 1 + len(extraTrackers); private && count != 1 || !private && count != want {
			t.Fatalf("私有=%v：加了 %d 个 Tracker", private, count)
		}
	}
}

// 用磁力链接打开的私有种子：拿到种子信息之前分不出来，会先加上公开 Tracker；拿到以后要去掉，记下来的只能是磁力链接自己带的。
// 确认私有但自己没带 Tracker 的，不能继续用程序补入的公开地址。
func TestPrivateMagnetTrackers(t *testing.T) {
	const own = "udp://pt.example:1/announce"
	for _, c := range []struct {
		private bool
		tr      string // 磁力链接自己带的 Tracker
		want    int
	}{
		{false, own, 2 + len(extraTrackers)},
		{true, own, 1},
		{true, "", 0},
	} {
		parent := t.TempDir()
		mi, seeder := seed(t, parent, "pt.bin", map[string][]byte{"": random(100 << 10)}, 0)
		if c.private {
			info, _ := mi.UnmarshalInfo()
			info.Private = &c.private
			mi.InfoBytes, _ = bencode.Marshal(info)
			seeder = seedInfo(t, parent, mi, 0)
		}
		m := testManager(t, nil)
		m.noTrackers = false
		if err := os.MkdirAll(m.dir, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(m.trackerPath(), []byte("udp://a.example:1/announce\n"), 0o644); err != nil { // 刚取过：不会再上网取
			t.Fatal(err)
		}
		var added *torrent.Torrent
		m.testAdded = func(tt *torrent.Torrent) { added = tt; tt.AddClientPeer(seeder) }
		uri := "magnet:?xt=urn:btih:" + mi.HashInfoBytes().HexString()
		if c.tr != "" {
			uri += "&tr=" + url.QueryEscape(c.tr)
		}
		ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
		s, err := NewProvider(m).Open(ctx, share.Link{Provider: ProviderID, URL: uri, Extra: map[string]string{"kind": "magnet"}}, "")
		cancel()
		if c.private && c.tr == "" {
			if err == nil || !strings.Contains(err.Error(), "原始种子") {
				t.Errorf("没有自带地址时应提示重新打开原始种子，实际为 %v", err)
			}
			again, stop := context.WithTimeout(context.Background(), time.Second)
			defer stop()
			if _, err := m.magnetInfo(again, uri); err == nil || !strings.Contains(err.Error(), "原始种子") {
				t.Error("再次打开不应自动使用公开地址")
			}
		} else if err != nil {
			t.Fatal(err)
		} else if s.Title() != "pt.bin" {
			t.Fatalf("标题 %q", s.Title())
		}
		saved, err := m.loadCached(mi.HashInfoBytes())
		if err != nil {
			t.Fatal(err)
		}
		live := added.Metainfo()
		for name, got := range map[string][]string{"记下来的": saved.AnnounceList.DistinctValues(), "正在联系的": live.AnnounceList.DistinctValues()} {
			if len(got) != c.want || c.tr != "" && !slices.Contains(got, c.tr) {
				t.Fatalf("私有=%v、自带=%q：%s Tracker 是 %v", c.private, c.tr, name, got)
			}
		}
	}
}

func TestKeyed(t *testing.T) {
	for u, want := range map[string]bool{
		"https://pt.example/announce.php?passkey=0123456789abcdef0123456789abcdef":        true,
		"https://tracker.pt.example/announce?credential=c2lnbj0wMTIzNDU2Nzg5YWJjZGVm&x=1": true,
		"http://tracker.example:2710/0123456789abcdef0123456789abcdef/announce":           true,
		"https://example.org/announce/0123456789abcdef0123456789abcdef":                   true,
		"udp://tracker.opentrackr.org:1337/announce":                                      false,
		"https://a-very-long-tracker-hostname.example.org:443/announce":                   false,
		"https://example.org/open_tracker_for_everyone/announce":                          false,
		"http://bt.example.org/ann?magnet":                                                false,
		"udp://open.example.org:1337":                                                     false,
	} {
		if got := keyed(metainfo.AnnounceList{{u}}) != nil; got != want {
			t.Errorf("%s：%v，应该 %v", u, got, want)
		}
	}
	list := metainfo.AnnounceList{{"udp://a.example/announce", "https://pt.example/0123456789abcdef0/announce"}, {"udp://b.example/announce"}}
	if got := keyed(list); len(got) != 1 || len(got[0]) != 1 || len(list[0]) != 2 {
		t.Errorf("混着公开的：%v；原来的 %v", got, list)
	}
}

// PT 站的（Tracker 带个人密钥的私有种子）：打开磁力链接、下载、下载旧版本留下的任务，公开 Tracker 一次都不联系。
func TestKeyedNeverMeetsPublic(t *testing.T) {
	// Drop 返回时 Tracker 的 stopped 请求可能还在路上。等本轮结束再清零，
	// 否则解析时允许的公开请求会误算成下载时泄露。
	waitDone := func(done <-chan struct{}) {
		t.Helper()
		select {
		case <-done:
		case <-time.After(5 * time.Second):
			t.Fatal("未收到本机 Tracker 的结束通知")
		}
	}
	serve := func(n *atomic.Int32, done chan<- struct{}) string {
		s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			n.Add(1)
			if r.URL.Query().Get("event") == "stopped" {
				select {
				case done <- struct{}{}:
				default:
					t.Error("本机 Tracker 收到重复结束通知")
				}
			}
			_, _ = io.WriteString(w, "d8:intervali1800e5:peers0:e")
		}))
		t.Cleanup(s.Close)
		return s.URL
	}
	defer func(old []string) { extraTrackers = old }(extraTrackers)
	for _, c := range []struct {
		name, path string
		public     bool
	}{
		{"带密钥", "/0123456789abcdef0123/announce", false},
		{"不带密钥", "/announce", true}, // 拿到种子信息以前分不出来，会先问一下公开的：顺便说明这个测试看得出来
	} {
		var own, public atomic.Int32
		ownDone, publicDone := make(chan struct{}, 1), make(chan struct{}, 1)
		t.Cleanup(func() { // 客户端和两台本机服务器都关闭后，补查最后迟到的请求。
			if n := public.Load(); n != 0 {
				t.Errorf("%s，公开 Tracker 还有 %d 次请求", c.name, n)
			}
		})
		ownURL, publicURL := serve(&own, ownDone), serve(&public, publicDone)+"/announce"
		extraTrackers = []string{publicURL}
		parent := t.TempDir()
		mi, _ := seed(t, parent, "pt.bin", map[string][]byte{"": random(100 << 10)}, 0)
		info, _ := mi.UnmarshalInfo()
		yes := true
		info.Private = &yes
		mi.InfoBytes, _ = bencode.Marshal(info)
		seeder := seedInfo(t, parent, mi, 0)
		m := testManager(t, seeder)
		config := m.testConfig
		m.testConfig = func(cfg *torrent.ClientConfig) { config(cfg); cfg.DisableTrackers = false }
		m.noTrackers = false
		if err := os.MkdirAll(m.dir, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(m.trackerPath(), []byte(publicURL+"\n"), 0o644); err != nil { // 刚取过：不会再上网取
			t.Fatal(err)
		}
		m.testAdded = func(tt *torrent.Torrent) {
			waitPublic := c.public && tt.Info() == nil // 只有无密钥解析的对照组会问公开 Tracker
			go func() {
				for i := 0; i < 100 && (own.Load() == 0 || (waitPublic && public.Load() == 0)); i++ {
					time.Sleep(50 * time.Millisecond)
				}
				time.Sleep(300 * time.Millisecond)
				tt.AddClientPeer(seeder)
			}()
		}
		ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
		defer cancel()
		uri := "magnet:?xt=urn:btih:" + mi.HashInfoBytes().HexString() + "&tr=" + url.QueryEscape(ownURL+c.path)
		got, err := m.magnetInfo(ctx, uri)
		if err != nil {
			t.Fatal(err)
		}
		waitDone(ownDone)
		if c.public {
			waitDone(publicDone)
		}
		if own.Load() == 0 || (public.Load() > 0) != c.public {
			t.Fatalf("%s，打开时：自己的 %d 次，公开的 %d 次", c.name, own.Load(), public.Load())
		}
		if c.public {
			public.Store(0)
		}
		for _, stage := range []string{"下载", "下载旧版本留下的任务"} {
			s := open(t, m, got)
			if stage != "下载" {
				old := *got
				old.AnnounceList = append(old.AnnounceList.Clone(), []string{publicURL})
				if err := m.saveCached(&old, old.HashInfoBytes()); err != nil {
					t.Fatal(err)
				}
			}
			root, _ := s.List(ctx, "")
			_, _, raw, _ := s.Bundle(root)
			src, err := NewResolver(m).Resolve(ctx, raw, false)
			if err != nil {
				t.Fatal(err)
			}
			own.Store(0)
			if err := src.Fetch(ctx, filepath.Join(t.TempDir(), "pt.pandl"), func(engine.FetchProgress) {}); err != nil {
				t.Fatalf("%s，%s：%v", c.name, stage, err)
			}
			waitDone(ownDone)
			if own.Load() == 0 || public.Load() > 0 {
				t.Fatalf("%s，%s：自己的 %d 次，公开的 %d 次", c.name, stage, own.Load(), public.Load())
			}
		}
	}
}

func TestIdleReason(t *testing.T) {
	for _, c := range []struct {
		conns, have, missing int
		started, noDHT       bool
		waited               time.Duration
		want                 string
	}{
		{0, 0, 10, false, false, 6 * time.Second, "正在寻找"},
		{0, 0, 10, false, false, 2 * time.Minute, "可能已经没人做种"},
		{0, 0, 10, false, true, 40 * time.Second, "没有转发 UDP"},
		{0, 0, 10, true, false, 6 * time.Second, "暂时没有可连接的用户"},
		{3, 0, 10, false, false, 6 * time.Second, "连上了 3 个用户，但他们手里都没有"},
		{3, 0, 2, true, false, 6 * time.Second, "没有剩下的部分"},
		{3, 5, 10, false, true, 6 * time.Second, "在排队"},
	} {
		if got := idleReason(c.conns, c.have, c.missing, c.started, c.noDHT, c.waited); !strings.Contains(got, c.want) {
			t.Errorf("%+v：%q", c, got)
		}
	}
}

func TestLastPort(t *testing.T) {
	m := New(t.TempDir(), nil)
	_ = os.MkdirAll(m.dir, 0o755)
	if m.lastPort() != 0 {
		t.Fatal("第一次应该是 0（随机）")
	}
	m.savePort(45678)
	if m.lastPort() != 45678 {
		t.Fatal("没记住端口")
	}
	_ = os.WriteFile(m.portPath(), []byte("80"), 0o644)
	if m.lastPort() != 0 {
		t.Fatal("不合适的端口不能用")
	}
}
