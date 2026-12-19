// Package torrent 是 BT 下载：磁力链接、.torrent 种子（网址或本地文件）。
//
// 和网盘分享一样用：打开 = 拿到种子信息（磁力链接要先从 DHT / Tracker / 别的用户那里取元数据），
// 列目录 = 种子里的文件树。下载时一个种子是一个任务（只下勾选的文件，见 share.Bundler），
// 数据由 BT 库直接写进队列给的临时位置（单文件：xxx.pandl；多文件：文件夹 xxx.pandl\），不写两遍，
// 下完由队列改成正式名字。下完就停（不做种）。
//
// 用 anacrolix/torrent（MPL-2.0，纯 Go，编译时加 nowebtorrent 标签去掉 WebRTC）。
package torrent

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"log/slog"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/anacrolix/dht/v2"
	alog "github.com/anacrolix/log"
	"github.com/anacrolix/torrent"
	"github.com/anacrolix/torrent/metainfo"
	"github.com/anacrolix/torrent/storage"
	infohash_v2 "github.com/anacrolix/torrent/types/infohash-v2"
	"golang.org/x/time/rate"

	"pandl/internal/engine"
	"pandl/internal/fsutil"
	"pandl/internal/share"
)

// ProviderID 是 BT 种子的平台 ID。
const ProviderID = share.Torrent

// 磁力链接拿元数据或网址下载种子文件的等待上限。
const metadataTimeout = 3 * time.Minute

// 种子文件（.torrent）最大多少：正常的几十 KB 到几 MB。
const maxTorrentFile = 32 << 20

// 内置的公开 Tracker：磁力链接常常不带 Tracker，只靠 DHT 找人很慢，加上这些能快很多。
// 网上的列表取不到时用它们（见 swarm.go）。
var extraTrackers = []string{
	"udp://tracker.opentrackr.org:1337/announce",
	"udp://open.stealth.si:80/announce",
	"udp://tracker.torrent.eu.org:451/announce",
	"udp://exodus.desync.com:6969/announce",
	"udp://open.demonii.com:1337/announce",
	"udp://explodie.org:6969/announce",
	"http://tracker.opentrackr.org:1337/announce", // 下面是 HTTP 的：UDP 不通的网络（大多数代理）只能靠它们
	"http://tracker.qu.ax:6969/announce",
	"http://open.tracker.cl:1337/announce",
	"http://t.overflow.biz:6969/announce",
	"http://tracker.mywaifu.best:6969/announce",
	"http://tracker.renfei.net:8080/announce",
	"http://tracker.dler.org:6969/announce",
	"https://tracker.nekomi.cn:443/announce",
	"https://tracker.7471.top:443/announce",
	"https://tracker.pmman.tech:443/announce",
}

// Manager 持有 BT 客户端（第一次用到时才启动：监听端口、加入 DHT），电脑、手机共用。
type Manager struct {
	dir  string       // 种子信息缓存：<dir>\<infohash>.torrent
	http *http.Client // 下载 .torrent 网址用

	mu      sync.Mutex
	client  *torrent.Client
	private *torrent.Client // 与公开任务隔离，未拿到私有标记时也不能加入 DHT 或交换节点
	started time.Time       // client 是什么时候启动的
	closed  bool
	running map[metainfo.Hash]bool // 正在下载的种子（同一个种子同时只能有一个任务）

	limit *rate.Limiter // 下载限速，所有种子共用

	fetching  atomic.Bool // 正在取公开 Tracker 列表
	trackerMu sync.Mutex  // 公开清单晚到时，不能把已撤下的地址加回私有任务

	// 测试用：改客户端设置（关掉 DHT、Tracker）、种子加进客户端后（加上本地做种的节点）
	testConfig func(*torrent.ClientConfig)
	testAdded  func(*torrent.Torrent)
	testPoll   <-chan time.Time // 让测试控制进度轮询
	noTrackers bool
}

// New 创建 BT 管理器。dataDir 是引擎的数据目录。
func New(dataDir string, httpClient *http.Client) *Manager {
	if httpClient == nil {
		httpClient = http.DefaultClient
	}
	return &Manager{dir: filepath.Join(dataDir, "torrent"), http: httpClient, running: map[metainfo.Hash]bool{},
		limit: rate.NewLimiter(rate.Inf, 1<<20)} // 一次能攒的额度不能比一次读的数据小，不然 BT 库会崩溃
}

// Close 关掉 BT 客户端（退出时调用）。
func (m *Manager) Close() {
	m.mu.Lock()
	public, private := m.client, m.private
	m.client, m.private = nil, nil
	m.closed = true
	m.mu.Unlock()
	if public != nil || private != nil {
		done := make(chan struct{})
		go func() {
			var wg sync.WaitGroup
			if public != nil {
				wg.Go(func() { m.saveNodes(public); public.Close() })
			}
			if private != nil {
				wg.Go(func() { private.Close() })
			}
			wg.Wait()
			close(done)
		}()
		select {
		case <-done:
		case <-time.After(5 * time.Second): // 关闭时要向 Tracker 告别，网络不通时不等太久
		}
	}
}

func (m *Manager) getClient() (*torrent.Client, error) {
	return m.clientFor(false)
}

func (m *Manager) clientFor(private bool) (*torrent.Client, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.closed {
		return nil, errors.New("程序正在退出")
	}
	target := &m.client
	if private {
		target = &m.private
	}
	if *target != nil {
		return *target, nil
	}
	if err := os.MkdirAll(m.dir, 0o755); err != nil {
		return nil, fmt.Errorf("无法创建 BT 数据目录：%w", err)
	}
	cfg := torrent.NewDefaultClientConfig()
	cfg.Seed = false // 下完不做种
	if private {
		cfg.DataDir = filepath.Join(m.dir, "private-data")
		cfg.ListenPort = 0
		cfg.NoDefaultPortForwarding = true
		cfg.NoDHT = true
		cfg.PeriodicallyAnnounceTorrentsToDht = false
		cfg.DisablePEX = true
		cfg.LocalServiceDiscovery = nil
	} else {
		cfg.DataDir = filepath.Join(m.dir, "data") // 只是兜底：每个任务都会给自己的存储位置
		cfg.ListenPort = m.lastPort()              // 上次的端口；第一次用是 0 = 随机
		cfg.DhtStartingNodes = func(string) dht.StartingNodesGetter { return m.dhtStart }
	}
	cfg.Logger = alog.Default.FilterLevel(alog.Error)
	cfg.Slogger = quietLogger()
	cfg.HTTPProxy = engine.AbroadProxy // 很多公开 Tracker 在国内连不上：设了代理就走代理（下载的数据不走）
	// 默认每秒只试 10 个人、同时只试 25 个：公开的种子里大半是连不上的，要多试才快
	cfg.DialRateLimiter = rate.NewLimiter(40, 40)
	cfg.DownloadRateLimiter = m.limit
	cfg.HalfOpenConnsPerTorrent = 50
	cfg.TotalHalfOpenConns = 150
	cfg.TorrentPeersHighWater = 1000
	if runtime.GOOS != "android" {
		cfg.EstablishedConnsPerTorrent = 100
	}
	if m.testConfig != nil {
		m.testConfig(cfg)
	}
	cl, err := torrent.NewClient(cfg)
	if err != nil && cfg.ListenPort != 0 { // 上次的端口被别的软件占了：换一个
		cfg.ListenPort = 0
		cl, err = torrent.NewClient(cfg)
	}
	if err != nil {
		return nil, fmt.Errorf("BT 组件启动失败：%w", err)
	}
	*target = cl
	if !cfg.NoDHT {
		m.started = time.Now()
		m.savePort(cl.LocalPort())
		go m.keepNodes(cl)
	}
	return cl, nil
}

// ---------------------------------------------------------------- 链接

func (m *Manager) cachePath(ih metainfo.Hash) string {
	return filepath.Join(m.dir, ih.HexString()+".torrent")
}

// infoKey 是这个种子的编号：v1 和混合种子就是 infohash；只有 v2 的用 v2 哈希的前 20 个字节
// （BT 网络里找人时用的也是它）。
func infoKey(mi *metainfo.MetaInfo, info *metainfo.Info) metainfo.Hash {
	if info.HasV1() {
		return mi.HashInfoBytes()
	}
	h := infohash_v2.HashBytes(mi.InfoBytes)
	return *h.ToShort()
}

// 兼容旧版对纯 v2 使用的 SHA-1 编号，以及 v2 和混合种子的截短编号。
func matchesInfoHash(ih metainfo.Hash, mi *metainfo.MetaInfo, info *metainfo.Info) bool {
	if mi.HashInfoBytes() == ih {
		return true
	}
	if !info.HasV2() {
		return false
	}
	h := infohash_v2.HashBytes(mi.InfoBytes)
	return *h.ToShort() == ih
}

func (m *Manager) loadCached(ih metainfo.Hash) (*metainfo.MetaInfo, error) {
	return metainfo.LoadFromFile(m.cachePath(ih))
}

func (m *Manager) saveCached(mi *metainfo.MetaInfo, ih metainfo.Hash) error {
	if err := os.MkdirAll(m.dir, 0o755); err != nil {
		return err
	}
	var b strings.Builder
	if err := mi.Write(&b); err != nil {
		return err
	}
	return fsutil.WriteFileAtomic(m.cachePath(ih), []byte(b.String()))
}

// metainfo 取种子信息：缓存里有就直接用；磁力链接连 DHT / Tracker 去取；种子网址下载；本地种子文件直接读。
func (m *Manager) metainfo(ctx context.Context, link share.Link) (*metainfo.MetaInfo, error) {
	switch link.Extra["kind"] {
	case "magnet":
		return m.magnetInfo(ctx, link.URL)
	case "url":
		// 下载用的 HTTP 客户端没有整个请求的时限。响应头到了也可能一直等不到正文。
		ctx, cancel := context.WithTimeout(ctx, metadataTimeout)
		defer cancel()
		req, err := http.NewRequestWithContext(ctx, http.MethodGet, link.URL, nil)
		if err != nil {
			return nil, err
		}
		resp, err := m.http.Do(req)
		if err != nil {
			return nil, fmt.Errorf("下载种子文件失败：%w", err)
		}
		defer resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			return nil, fmt.Errorf("下载种子文件失败：HTTP %d", resp.StatusCode)
		}
		mi, err := metainfo.Load(io.LimitReader(resp.Body, maxTorrentFile))
		if stopped := ctx.Err(); stopped != nil {
			// bencode 读到一半中断会把网络错误包装成语法错误。保留取消和超时的实际原因。
			return nil, stopped
		}
		if err != nil {
			return nil, fmt.Errorf("这不是有效的种子文件：%w", err)
		}
		return mi, m.remember(mi)
	case "file":
		mi, err := metainfo.LoadFromFile(link.URL)
		if err != nil {
			return nil, fmt.Errorf("读取种子文件失败：%w", err)
		}
		return mi, m.remember(mi)
	}
	return nil, fmt.Errorf("不认识的种子链接：%s", link.URL)
}

// remember 把种子信息存进缓存（下载任务靠它，不用再去网上取）。
func (m *Manager) remember(mi *metainfo.MetaInfo) error {
	info, err := mi.UnmarshalInfo()
	if err != nil {
		return fmt.Errorf("这不是有效的种子文件：%w", err)
	}
	if isPrivate(&info) {
		mi.AnnounceList = m.privateTrackers(mi.UpvertedAnnounceList())
		mi.Announce, mi.Nodes = "", nil
	}
	if err := m.saveCached(mi, infoKey(mi, &info)); err != nil {
		return fmt.Errorf("保存种子信息失败：%w", err)
	}
	return nil
}

func privateSourceError(mi *metainfo.MetaInfo) error {
	if len(mi.AnnounceList) == 0 && len(mi.UrlList) == 0 {
		return engine.Permanent(errors.New("这是私有种子，缺少站点自己的下载地址，请从原站点重新打开原始种子"))
	}
	return nil
}

func (m *Manager) magnetInfo(ctx context.Context, uri string) (*metainfo.MetaInfo, error) {
	spec, err := torrent.TorrentSpecFromMagnetUri(uri)
	if err != nil {
		return nil, fmt.Errorf("磁力链接格式不对：%w", err)
	}
	key := spec.InfoHash
	if key.IsZero() {
		if !spec.InfoHashV2.Ok {
			return nil, errors.New("磁力链接里没有种子的特征码（xt=urn:btih:…）")
		}
		key = *spec.InfoHashV2.Value.ToShort()
	}
	keys := keyed(spec.Trackers)
	if mi, err := m.loadCached(key); err == nil {
		// 缓存名只用于定位。按磁力中给出的完整编号逐个核对，避免重新粘贴后列出另一份种子。
		if !spec.InfoHash.IsZero() && mi.HashInfoBytes() != spec.InfoHash ||
			spec.InfoHashV2.Ok && infohash_v2.HashBytes(mi.InfoBytes) != spec.InfoHashV2.Value {
			return nil, engine.Permanent(errors.New("种子缓存和磁力链接不符，请重新打开原始种子"))
		}
		if info, err := mi.UnmarshalInfo(); err == nil && isPrivate(&info) {
			// 优先本次明确给的密钥。旧缓存没有站点地址时，也允许用户补上。
			own := m.privateTrackers(mi.UpvertedAnnounceList())
			if keys != nil {
				own = keys
			} else if len(own) == 0 {
				own = m.privateTrackers(spec.Trackers)
			}
			if mi.Announce != "" || len(mi.Nodes) > 0 || keys != nil && len(mi.UrlList) > 0 ||
				!slices.EqualFunc(mi.AnnounceList, own, slices.Equal[[]string]) {
				mi.Announce, mi.AnnounceList, mi.Nodes = "", own, nil
				if keys != nil {
					mi.UrlList = nil
				}
				if err := m.saveCached(mi, key); err != nil {
					return nil, err
				}
			}
			return mi, privateSourceError(mi)
		}
		return mi, nil
	}
	if keys != nil {
		// AddTorrentSpec 一调用就会开始联络。先去掉混入的公开地址和直接指定的其他来源。
		spec.Trackers = keys
		spec.Sources, spec.PeerAddrs, spec.Webseeds = nil, nil, nil
	}
	cl, err := m.clientFor(keys != nil)
	if err != nil {
		return nil, err
	}
	spec.DeferStorageOpen = true // 只要种子信息：不建文件、不下数据
	spec.DisallowDataDownload = true
	own := metainfo.AnnounceList(spec.Trackers).Clone()
	t, isNew, err := cl.AddTorrentSpec(spec)
	if err != nil {
		return nil, fmt.Errorf("添加磁力链接失败：%w", err)
	}
	if isNew {
		defer t.Drop()
	}
	if m.testAdded != nil {
		m.testAdded(t)
	}
	ctx, cancel := context.WithTimeout(ctx, metadataTimeout)
	defer cancel()
	if keys == nil { // 带着个人密钥的是 PT 站的：从一开始就只找它自己的
		m.addTrackers(context.WithoutCancel(ctx), t)
	}
	select {
	case <-t.GotInfo():
	case <-ctx.Done():
		if errors.Is(ctx.Err(), context.DeadlineExceeded) {
			if m.noDHT(cl) {
				return nil, engine.Permanent(errors.New("等了 3 分钟还没拿到种子信息：" + noDHTHint + "；也可能已经没人分享这个资源了"))
			}
			return nil, engine.Permanent(errors.New("等了 3 分钟还没拿到种子信息：可能已经没有人在分享这个资源了"))
		}
		return nil, ctx.Err()
	}
	mi := t.Metainfo()
	if info := t.Info(); info != nil && isPrivate(info) {
		// 即使原链接没有 Tracker，也要撤掉程序临时补入的公开地址。
		mi.AnnounceList = m.privateTrackers(own)
		m.trackerMu.Lock()
		t.ModifyTrackers(mi.AnnounceList)
		m.trackerMu.Unlock()
		if err := m.saveCached(&mi, infoKey(&mi, info)); err != nil {
			return nil, err
		}
		return &mi, privateSourceError(&mi)
	}
	return &mi, m.remember(&mi)
}

// ---------------------------------------------------------------- 打开（列文件）

// Provider 实现 share.Provider。
type Provider struct{ m *Manager }

// NewProvider 创建 BT 种子的「网盘」。
func NewProvider(m *Manager) *Provider { return &Provider{m: m} }

// ID 返回平台 ID。
func (p *Provider) ID() string { return ProviderID }

// Open 拿到种子信息，列出里面的文件。
func (p *Provider) Open(ctx context.Context, link share.Link, _ string) (share.Session, error) {
	mi, err := p.m.metainfo(ctx, link)
	if err != nil {
		return nil, err
	}
	info, err := mi.UnmarshalInfo()
	if err != nil {
		return nil, fmt.Errorf("种子信息损坏：%w", err)
	}
	s := &session{ih: infoKey(mi, &info), info: &info, files: info.UpvertedFiles()}
	s.build()
	return s, nil
}

type session struct {
	ih    metainfo.Hash
	info  *metainfo.Info
	files []metainfo.FileInfo
	tree  map[string][]share.Entry // 目录 ID → 里面的文件和文件夹
}

func fileID(i int) string { return "f:" + strconv.Itoa(i) }

// single：单文件种子（里面就一个文件，没有文件夹）。只有 v2 的种子没有 Files，单文件是「文件树里只有一个和种子同名的文件」。
func single(info *metainfo.Info) bool {
	if info.HasV1() {
		return len(info.Files) == 0
	}
	fs := info.UpvertedFiles()
	if len(fs) != 1 {
		return false
	}
	p := fs[0].BestPath()
	return len(p) == 0 || len(p) == 1 && p[0] == info.BestName()
}

func (s *session) build() {
	s.tree = map[string][]share.Entry{"": {}}
	if single(s.info) {
		s.tree[""] = append(s.tree[""], share.Entry{ID: fileID(0), Name: s.info.BestName(), Size: s.info.TotalLength(),
			Path: s.info.BestName()})
		return
	}
	dirs := map[string]bool{}
	for i, f := range s.files {
		parts := f.BestPath()
		if len(parts) == 0 {
			continue
		}
		parent := ""
		for level, d := range parts[:len(parts)-1] {
			id := dirKey(parent, d)
			if !dirs[id] {
				dirs[id] = true
				s.tree[parent] = append(s.tree[parent], share.Entry{ID: id, Name: d, IsDir: true, Size: -1,
					Path: strings.Join(parts[:level+1], "/")})
			}
			parent = id
		}
		s.tree[parent] = append(s.tree[parent], share.Entry{ID: fileID(i), Name: parts[len(parts)-1],
			Size: f.Length, Path: strings.Join(parts, "/")})
	}
	for _, list := range s.tree {
		sort.SliceStable(list, func(a, b int) bool {
			if list[a].IsDir != list[b].IsDir {
				return list[a].IsDir
			}
			return strings.ToLower(list[a].Name) < strings.ToLower(list[b].Name)
		})
	}
}

// 正常目录沿用原 ID。分量含斜杠、为空或不能通过 JSON 原样传递时，
// 把这一层及其后代逐级编码，避免单层 "a/b" 与两级 "a"、"b" 展开同一份文件。
func dirKey(parent, name string) string {
	if strings.HasPrefix(parent, "dx:") {
		return fmt.Sprintf("%s/%x", parent, name)
	}
	if name == "" || strings.Contains(name, "/") || strings.ToValidUTF8(name, "") != name {
		return fmt.Sprintf("dx:%x/%x", parent, name)
	}
	if parent == "" {
		return "d:" + name
	}
	return parent + "/" + name
}

func (s *session) Title() string { return s.info.BestName() }

func (s *session) List(_ context.Context, dirID string) ([]share.Entry, error) {
	list, ok := s.tree[dirID]
	if !ok {
		return nil, errors.New("种子里没有这个文件夹")
	}
	return append([]share.Entry(nil), list...), nil
}

func (s *session) DownloadNote() string { return "" }

// taskSource 是保存在下载任务里的信息：哪个种子、勾选了哪些文件。
type taskSource struct {
	IH    string `json:"ih"`
	Files []int  `json:"files"`
}

func (s *session) TaskSource(e share.Entry) (json.RawMessage, error) {
	i, err := s.index(e)
	if err != nil {
		return nil, err
	}
	return json.Marshal(taskSource{IH: s.ih.HexString(), Files: []int{i}})
}

func (s *session) index(e share.Entry) (int, error) {
	i, err := strconv.Atoi(strings.TrimPrefix(e.ID, "f:"))
	if err != nil || !strings.HasPrefix(e.ID, "f:") || i < 0 || i >= len(s.files) {
		return 0, fmt.Errorf("种子里没有这个文件：%s", e.Name)
	}
	return i, nil
}

// Bundle 实现 share.Bundler：勾选的文件合成一个任务（名字是种子名，单文件种子就是那个文件名）。
func (s *session) Bundle(files []share.Entry) (string, int64, json.RawMessage, error) {
	src := taskSource{IH: s.ih.HexString()}
	var size int64
	seen := map[int]bool{}
	for _, e := range files {
		i, err := s.index(e)
		if err != nil {
			return "", 0, nil, err
		}
		if !seen[i] {
			seen[i] = true
			src.Files = append(src.Files, i)
			size += s.files[i].Length
		}
	}
	if len(src.Files) == 0 {
		return "", 0, nil, errors.New("没有选中文件")
	}
	sort.Ints(src.Files)
	raw, err := json.Marshal(src)
	return s.info.BestName(), size, raw, err
}

// ---------------------------------------------------------------- 下载

// Resolver 实现 queue.Resolver。
type Resolver struct{ m *Manager }

// NewResolver 创建 BT 任务的解析器。
func NewResolver(m *Manager) *Resolver { return &Resolver{m: m} }

// SetSpeedLimit 实现 queue.SpeedLimiter：设置里的限速，0 表示不限。
func (r *Resolver) SetSpeedLimit(bytesPerSec int64) {
	if bytesPerSec <= 0 {
		r.m.limit.SetLimit(rate.Inf)
	} else {
		r.m.limit.SetLimit(rate.Limit(bytesPerSec))
	}
}

// Resolve 给队列一个「平台自己写文件」的下载源（engine.Source.Fetch）。
func (r *Resolver) Resolve(_ context.Context, raw json.RawMessage, _ bool) (*engine.Source, error) {
	var src taskSource
	if err := json.Unmarshal(raw, &src); err != nil {
		return nil, engine.Permanent(fmt.Errorf("任务信息损坏：%w", err))
	}
	var ih metainfo.Hash
	if err := ih.FromHexString(src.IH); err != nil {
		return nil, engine.Permanent(fmt.Errorf("任务信息损坏：%w", err))
	}
	mi, err := r.m.loadCached(ih)
	if err != nil {
		return nil, engine.Permanent(errors.New("找不到这个种子的信息了，请重新打开磁力链接 / 种子再下载"))
	}
	info, err := mi.UnmarshalInfo()
	if err != nil {
		return nil, engine.Permanent(fmt.Errorf("种子信息损坏：%w", err))
	}
	// 缓存里的同名文件可能已被换掉。只核对原始 info，保留旧版的附加信息。
	if !matchesInfoHash(ih, mi, &info) {
		return nil, engine.Permanent(errors.New("种子缓存和下载任务不符，已停止下载，请重新打开原种子"))
	}
	if isPrivate(&info) {
		mi.AnnounceList = r.m.privateTrackers(mi.UpvertedAnnounceList())
		mi.Announce, mi.Nodes = "", nil
		if err := privateSourceError(mi); err != nil {
			return nil, err
		}
	}
	files := info.UpvertedFiles()
	// 旧任务的选择清单也要核对。空列表不能当成单文件，重复编号不能占用两份输出。
	if len(src.Files) == 0 || len(src.Files) > len(files) {
		return nil, engine.Permanent(errors.New("任务里的文件列表不对，请重新选择种子文件"))
	}
	picked := make([]bool, len(files))
	var size int64
	for _, i := range src.Files {
		if i < 0 || i >= len(files) || picked[i] {
			return nil, engine.Permanent(errors.New("任务里的文件编号不对"))
		}
		picked[i] = true
		size += files[i].Length
	}
	var selected []string
	var all []engine.SourceFile
	if !single(&info) {
		if _, err := indexFiles(files); err != nil {
			return nil, err
		}
		paths := mappedPaths(files)
		// 队列据此辨认旧版给没勾选的文件留下的残留。缺少路径的条目不列，名字对不上的一律不动。
		for i, p := range paths {
			if p != "" {
				all = append(all, engine.SourceFile{Relative: p, Size: files[i].Length})
			}
		}
		for _, i := range src.Files {
			if paths[i] == "" {
				return nil, engine.Permanent(errors.New("种子里有文件缺少路径，无法安全保存"))
			}
			selected = append(selected, paths[i])
		}
	}
	return &engine.Source{
		RelativeFiles: selected,
		AllFiles:      all,
		Size:          size,
		FileName:      info.BestName(),
		Fetch: func(ctx context.Context, path string, report func(engine.FetchProgress)) error {
			return r.m.fetch(ctx, mi, &info, src.Files, size, path, report)
		},
		// BT 的每一块数据收到时都按种子里的哈希校验过了
		Verify:     func(context.Context, string) error { return nil },
		VerifyName: "BT 分块哈希",
	}, nil
}

// layout 使用和队列输出清单一致的映射，单文件种子直接使用队列分配的路径。
func layout(info *metainfo.Info, path string) (baseDir string, rel func(i int) string) {
	if single(info) {
		return filepath.Dir(path), func(int) string { return filepath.Base(path) }
	}
	paths := mappedPaths(info.UpvertedFiles())
	return path, func(i int) string { return paths[i] }
}

func (m *Manager) fetch(ctx context.Context, mi *metainfo.MetaInfo, info *metainfo.Info, sel []int, size int64,
	path string, report func(engine.FetchProgress)) error {
	ih := infoKey(mi, info)
	m.mu.Lock()
	if m.running[ih] {
		m.mu.Unlock()
		return engine.Permanent(errors.New("这个种子已经有一个任务在下载了"))
	}
	m.running[ih] = true
	m.mu.Unlock()
	defer func() {
		m.mu.Lock()
		delete(m.running, ih)
		m.mu.Unlock()
	}()

	index, err := indexFiles(info.UpvertedFiles())
	if err != nil {
		return err
	}
	cl, err := m.clientFor(isPrivate(info))
	if err != nil {
		return err
	}
	baseDir, rel := layout(info, path)
	if err := os.MkdirAll(baseDir, 0o755); err != nil {
		return engine.Permanent(fmt.Errorf("无法创建下载目录：%w", err))
	}
	work, err := planWork(baseDir, info, sel, rel)
	if err != nil {
		return err
	}
	defer work.cleanup()
	opts := storage.NewFileClientOpts{
		ClientBaseDir:   work.root,
		TorrentDirMaker: func(base string, _ *metainfo.Info, _ metainfo.Hash) string { return base },
		FilePathMaker:   filePathMaker(index, func(i int) string { return work.names[i] }),
		PieceCompletion: storage.NewMapPieceCompletion(),
		DisableMmap:     true, // 下完要改名 / 删除：不用内存映射，关掉种子后文件马上能动
		KeepFileModes:   true, // 下好的文件不要设成只读
		Logger:          quietLogger(),
	}
	// 已由队列隔离临时路径。恢复时重新核对分块，不能只凭文件名和长度认定完整。
	opts.UsePartFiles.Set(false)
	st := storage.NewFileOpts(opts)
	defer st.Close()

	// 打开分享时取元数据加进去的同一个种子（或者上次没关干净的）：先去掉，换上这个任务的存储位置
	if old, ok := cl.Torrent(ih); ok {
		old.Drop()
		waitClosed(old)
	}
	spec, err := torrent.TorrentSpecFromMetaInfoErr(mi)
	if err != nil {
		return engine.Permanent(fmt.Errorf("种子信息损坏：%w", err))
	}
	spec.Storage = st
	if work.guard = engine.FetchGuard(ctx); work.guard != nil {
		spec.Storage = guardedStorage{ClientImpl: st, work: work}
	}
	t, _, err := cl.AddTorrentSpec(spec)
	if err != nil {
		return fmt.Errorf("添加种子失败：%w", err)
	}
	defer func() {
		t.Drop()
		waitClosed(t)
	}()
	// 种子库默认只停下载，不会让下面的等待结束。不要在回调中等待或关闭种子。
	writeErr := make(chan error, 1)
	t.SetOnWriteChunkError(func(err error) {
		select {
		case writeErr <- err:
		default:
		}
	})
	if m.testAdded != nil {
		m.testAdded(t)
	}
	if !isPrivate(info) {
		m.addTrackers(ctx, t)
	}
	select {
	case <-t.GotInfo():
	case <-ctx.Done():
		return ctx.Err()
	}
	files := t.Files()
	for _, i := range sel {
		files[i].Download()
	}

	poll := m.testPoll
	if poll == nil {
		tk := time.NewTicker(500 * time.Millisecond)
		defer tk.Stop()
		poll = tk.C
	}
	// 整份种子校验完时提前检查一次。部分勾选仍靠轮询，完成与否统一由 verifiedSelection 判断。
	verified := t.Complete().On()
	phase, reason := "", ""
	var lastRecv int64
	lastData, lastLook := time.Now(), time.Time{}
	for {
		stats := t.Stats()
		done, complete, err := verifiedSelection(ctx, t, sel, size, stats.TorrentGauges)
		if err != nil {
			return err
		}
		recv := stats.BytesReadUsefulData.Int64() // 包括网页源（ws=）收到的数据
		if recv > lastRecv {
			lastRecv, lastData = recv, time.Now()
		}
		report(engine.FetchProgress{Done: done, Size: size, Peers: stats.ActivePeers, Received: recv})
		// 「找用户」只在一阵子没收到数据时才显示：ActivePeers 不算网页源，
		// 只靠网页源下载的种子（例如 Sintel）用户数一直是 0，但数据在正常流进来
		idle := recv == 0 || time.Since(lastData) > 5*time.Second
		checking := stats.PiecesQueuedForHash + stats.PiecesHashing
		p := ""
		switch {
		case complete:
		case checking > 0 && (idle || stats.PiecesComplete+checking >= t.NumPieces()):
			p = "正在核对已经下载的部分"
		case !idle:
		default:
			if time.Since(lastLook) > 3*time.Second { // 要看每个人手里有哪些块，不用每次都看
				conns, have, missing := swarm(t, files, sel)
				reason, lastLook = idleReason(conns, have, missing, recv > 0, m.noDHT(cl), time.Since(lastData)), time.Now()
			}
			p = reason
		}
		if p != phase {
			phase = p
			engine.ReportPhase(ctx, p)
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		if complete {
			select {
			case err := <-writeErr:
				return engine.WriteError(err)
			default:
			}
			break
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case err := <-writeErr:
			return engine.WriteError(err)
		case <-verified:
			verified = nil // 避免完成信号一直可读，复核未通过时空转
		case <-poll:
		}
	}

	// 关掉种子并释放写入句柄后，再核对所选文件。
	t.Drop()
	waitClosed(t)
	return work.finish(info, sel, path)
}

// quietLogger：BT 库的日志只留错误（写进引擎日志），警告很多而且大多无害（例如两块同时下完、重复整理文件）。
func quietLogger() *slog.Logger {
	return slog.New(slog.NewTextHandler(log.Writer(), &slog.HandlerOptions{Level: slog.LevelError}))
}

func waitClosed(t *torrent.Torrent) {
	select {
	case <-t.Closed():
	case <-time.After(10 * time.Second):
	}
}
