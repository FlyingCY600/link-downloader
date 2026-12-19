// Package core 是软件的核心层：把链接识别、各网盘分享解析、下载队列串起来。
// 电脑版和安卓版都通过这一层使用网盘引擎，不直接碰下面的模块。
package core

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"log"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"pandl/internal/account"
	"pandl/internal/config"
	"pandl/internal/engine"
	"pandl/internal/fsutil"
	"pandl/internal/problem"
	"pandl/internal/provider/baidu"
	"pandl/internal/provider/direct"
	"pandl/internal/provider/mega"
	"pandl/internal/provider/pan123"
	"pandl/internal/provider/pikpak"
	"pandl/internal/provider/quark"
	"pandl/internal/provider/telegram"
	"pandl/internal/provider/torrent"
	"pandl/internal/queue"
	"pandl/internal/share"
)

// 一次最多添加的文件数（防止误选超大文件夹）。
const maxFilesPerAdd = 20000

// 解析结果多久没用就丢弃。
const sessionTTL = 30 * time.Minute

// 添加文件夹时同时读取的子文件夹数（太多容易被网盘限流）。
const walkConcurrency = 3

// AddProgress 是添加分享文件时读取文件夹的进度（大文件夹要读一会儿）。
type AddProgress struct {
	SessionID string `json:"sessionId"`
	Folders   int    `json:"folders"` // 已读取的文件夹数
	Files     int    `json:"files"`   // 已找到的文件数
}

// AddProgressSink 由外壳实现（可选）：接收 AddProgress，转发给界面。
type AddProgressSink interface {
	AddProgress(p AddProgress)
}

// ListProgress 是读取大文件夹（要分很多页读取）的进度：第一次带着第一页的内容，
// 界面可以先显示出来；之后只报告读到了多少条。读完时 listDir 照常返回完整列表。
type ListProgress struct {
	SessionID string        `json:"sessionId"`
	DirID     string        `json:"dirId"`
	Loaded    int           `json:"loaded"`
	Total     int           `json:"total"`             // 总条数，网盘没给时为 0
	Entries   []share.Entry `json:"entries,omitempty"` // 第一页
}

// ListProgressSink 由外壳实现（可选）：接收 ListProgress，转发给界面。
type ListProgressSink interface {
	ListProgress(p ListProgress)
}

// Options 是创建 Core 的参数。
type Options struct {
	Interactive bool // 桌面外壳可显示验证码；CLI 默认不等待人工输入。
	DataDir     string
	Defaults    config.Settings
	Events      queue.EventSink
	Protector   account.Protector // 账号加密方式，nil 表示用本平台默认（Windows 为 DPAPI）
	AppVersion  string            // 软件版本（Telegram 登录时显示在它的「设备」列表里）
}

// Core 是软件核心。所有方法都可以并发调用。
type Core struct {
	LoginWarning string
	interactive  bool
	captchas     *captchaBroker
	Queue        *queue.Manager
	accounts     *account.Store
	loginers     map[string]account.Loginer
	loginMu      sync.Mutex // 换号、退出和重登后交接任务不能交叉
	loginIDs     map[string]string
	providers    map[string]share.Provider
	stagers      map[string]stager
	// Telegram 是 Telegram 频道 / 群组的解析和登录（下载走同一个队列）。
	Telegram *telegram.Manager
	torrents *torrent.Manager // 磁力链接 / BT 种子

	dataDir string
	events  queue.EventSink

	base   context.Context // 在后台问网盘用：Close 时取消
	cancel context.CancelFunc
	asks   sync.WaitGroup         // 在后台问网盘的协程（见 begin）：Close 等它们收尾
	asking map[string]*sync.Mutex // 每个网盘一把锁：同时只问一次登录有没有效（创建后不变）
	pikpak *pikpak.Provider

	mu       sync.Mutex
	asked    map[string]time.Time // 最近一次问到登录有没有效的时间
	sessions map[string]*openShare

	stop      chan struct{}
	stopOnce  sync.Once
	closeDone chan struct{}
}

type openShare struct {
	link     share.Link
	sess     share.Session
	lastUsed time.Time

	stageMu    sync.Mutex // 一次只查一个；保护下面的空间缓存
	stage      share.Stage
	stageAt    time.Time
	stageOwner string
	stageAsked time.Time
}

// stager 由要先转存的平台的下载地址解析器实现：正在下载的临时文件占了多少空间。
type stager interface{ StagedBytes() int64 }

// New 创建核心。调用 Start 后开始下载。
func New(opts Options) (*Core, error) {
	captchas := newCaptchaBroker()
	if sink, ok := opts.Events.(CaptchaSink); ok {
		captchas.notify = sink.CaptchaAsked
	}
	var handler engine.CaptchaHandler
	if opts.Interactive {
		handler = captchas.ask
	}
	var c *Core
	q, err := queue.New(queue.Options{DataDir: opts.DataDir, Defaults: opts.Defaults, Events: opts.Events, CaptchaHandler: handler,
		OnExpired: func(provider string) { c.loginRefused(provider) }}) // Start 以后才会调用，那时 c 已经有了
	if err != nil {
		return nil, err
	}
	api, err := engine.NewAPIClient(q.Settings().Proxy)
	if err != nil {
		log.Printf("代理设置无效，接口请求不使用代理：%v", err)
		api, _ = engine.NewAPIClient("")
	}
	accounts, err := account.Open(filepath.Join(opts.DataDir, "accounts.dat"), opts.Protector)
	if err != nil {
		if accounts == nil {
			return nil, err
		}
		log.Printf("读取账号失败：%v", err) // 文件损坏或无法解密：当作没有登录
	}
	c = &Core{
		interactive: opts.Interactive,
		captchas:    captchas,
		Queue:       q,
		accounts:    accounts,
		loginers:    map[string]account.Loginer{},
		loginIDs:    map[string]string{},
		providers:   map[string]share.Provider{},
		sessions:    map[string]*openShare{},
		stop:        make(chan struct{}),
		dataDir:     opts.DataDir,
		events:      opts.Events,
		asking:      map[string]*sync.Mutex{},
		asked:       map[string]time.Time{},
	}
	if err != nil {
		c.LoginWarning = err.Error()
	}
	c.base, c.cancel = context.WithCancel(context.Background())
	c.torrents = torrent.New(opts.DataDir, q.Client())
	pk := pikpak.New(api, accounts)
	c.pikpak = pk
	for _, p := range []share.Provider{mega.New(api), baidu.New(api, accounts), quark.New(api, accounts), pan123.New(api, accounts),
		pk, torrent.NewProvider(c.torrents)} {
		c.providers[p.ID()] = p
	}
	for _, l := range []account.Loginer{pan123.NewLoginer(api), baidu.NewLoginer(api), quark.NewLoginer(api), pk.Loginer()} {
		c.loginers[l.Provider()] = l
		c.asking[l.Provider()] = &sync.Mutex{}
	}
	q.Register(share.Direct, direct.New(q.Client()))
	q.Register(share.Mega, mega.NewResolver(api))
	q.Register(share.Pan123, pan123.NewResolver(api, accounts))
	bd, qk := baidu.NewResolver(api, accounts), quark.NewResolver(api, accounts)
	q.Register(share.Baidu, bd)
	q.Register(share.Quark, qk)
	q.Register(share.PikPak, pk.Resolver())
	c.stagers = map[string]stager{share.Baidu: bd, share.Quark: qk} // PikPak 的临时文件下完进回收站，不会腾出空间
	q.Register(share.Torrent, torrent.NewResolver(c.torrents))
	tgm, err := telegram.New(telegram.Options{DataDir: opts.DataDir, Protector: opts.Protector, AppVersion: opts.AppVersion})
	if err != nil {
		return nil, err
	}
	c.Telegram = tgm
	if tgm.LoginWarning != "" {
		if c.LoginWarning != "" {
			c.LoginWarning = "网盘和 Telegram 登录信息" + account.ErrPreserved.Error()
		} else {
			c.LoginWarning = tgm.LoginWarning
		}
	}
	q.Register(telegram.ProviderID, telegram.NewResolver(tgm))
	return c, nil
}

// Start 开始调度下载。
func (c *Core) Start() {
	c.Queue.Start()
	go c.gcLoop()
}

// 退出时最多等 PikPak 换令牌这么久（界面等引擎退出最多 8 秒）。
const leaveWait = 4 * time.Second

// Close 停止下载并保存状态。
func (c *Core) Close() {
	c.stopOnce.Do(func() {
		c.closeDone = make(chan struct{})
		go c.shutdown()
	})
	select {
	case <-c.closeDone:
	case <-time.After(6 * time.Second):
		log.Print("引擎退出已等了 6 秒，停止等待")
	}
}

func (c *Core) shutdown() {
	defer close(c.closeDone)
	saved := c.pikpak.Leave(leaveWait) // 要在取消之前，之后就不会再开始换令牌了
	close(c.stop)
	c.mu.Lock()
	c.cancel()
	c.mu.Unlock()
	c.captchas.close()
	var wg sync.WaitGroup
	for _, finish := range []func(){c.Queue.Close, c.Telegram.Close, c.torrents.Close, saved, c.asks.Wait} {
		wg.Add(1)
		go func(fn func()) {
			defer wg.Done()
			fn()
		}(finish)
	}
	wg.Wait()
}

// begin：要在后台问网盘了。软件正在退出时返回 false（不要问了）；返回 true 时问完要 c.asks.Done()。
func (c *Core) begin() bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.base.Err() != nil {
		return false
	}
	c.asks.Add(1)
	return true
}

// Detect 从文字里识别链接。
func (c *Core) Detect(text string) share.DetectResult { return share.Detect(text) }

// AddResult 是添加任务的结果。
type AddResult struct {
	Added     []queue.TaskView `json:"added"`
	Errors    []string         `json:"errors"`
	Duplicate string           `json:"duplicate,omitempty"` // 同一批已接单，明确再下一份时回传这个批次号
}

// AddDirect 添加普通直链。
func (c *Core) AddDirect(urls []string, saveDir string) AddResult {
	res := AddResult{Added: []queue.TaskView{}, Errors: []string{}}
	for _, u := range urls {
		src, name, err := direct.Encode(u)
		if err != nil {
			res.Errors = append(res.Errors, err.Error())
			continue
		}
		v, err := c.Queue.Add(queue.AddRequest{Provider: share.Direct, Source: src, Name: name, SaveDir: saveDir, Size: -1})
		if err != nil {
			res.Errors = append(res.Errors, fmt.Sprintf("%s：%v", u, err))
			continue
		}
		res.Added = append(res.Added, v)
	}
	return res
}

// OpenResult 是打开分享的结果。需要提取码时 NeedPassword 为 true，其余字段为空。
type OpenResult struct {
	SessionID     string        `json:"sessionId"`
	Provider      string        `json:"provider"`
	ProviderName  string        `json:"providerName"`
	Title         string        `json:"title"`
	Entries       []share.Entry `json:"entries"`
	NeedPassword  bool          `json:"needPassword"`
	PasswordLabel string        `json:"passwordLabel"`
	WrongPassword bool          `json:"wrongPassword"`
	DownloadNote  string        `json:"downloadNote"` // 不为空表示暂时不能下载及原因
}

// OpenShare 打开分享并列出根目录。pwd 为用户输入的提取码（为空时用链接里自带的）。
func (c *Core) OpenShare(ctx context.Context, link share.Link, pwd string) (OpenResult, error) {
	ctx = c.captchaContext(ctx)
	p := c.providers[link.Provider]
	if p == nil {
		return OpenResult{}, fmt.Errorf("暂不支持：%s", share.ProviderName(link.Provider))
	}
	res := OpenResult{Provider: link.Provider, ProviderName: share.ProviderName(link.Provider), Entries: []share.Entry{}}
	if strings.TrimSpace(pwd) == "" {
		pwd = link.Pwd
	}
	asked := c.askWhileOpening(link.Provider)
	sess, err := p.Open(ctx, link, pwd)
	var pe *share.PasswordError
	if errors.As(err, &pe) {
		res.NeedPassword = true
		res.PasswordLabel = pe.Label
		res.WrongPassword = pe.Wrong
		return res, nil
	}
	if err != nil {
		return OpenResult{}, err
	}
	entries, err := sess.List(ctx, "")
	if err != nil {
		return OpenResult{}, err
	}
	sid := newID()
	c.mu.Lock()
	c.sessions[sid] = &openShare{link: link, sess: sess, lastUsed: time.Now()}
	c.mu.Unlock()
	if asked != nil {
		select {
		case <-asked:
		case <-time.After(askWait):
		case <-ctx.Done():
		}
	}
	res.SessionID = sid
	res.Title = sess.Title()
	res.Entries = entries
	res.DownloadNote = sess.DownloadNote()
	return res, nil
}

func (c *Core) session(sid string) (*openShare, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	s := c.sessions[sid]
	if s == nil {
		return nil, problem.With(problem.Session, errors.New("解析结果已过期，请重新解析链接"))
	}
	s.lastUsed = time.Now()
	return s, nil
}

// ListShareDir 列出分享里的子目录。
func (c *Core) ListShareDir(ctx context.Context, sid, dirID string) ([]share.Entry, error) {
	ctx = c.captchaContext(ctx)
	s, err := c.session(sid)
	if err != nil {
		return nil, err
	}
	if sink, ok := c.events.(ListProgressSink); ok {
		var last atomic.Int64
		ctx = share.WithListProgress(ctx, func(loaded, total int, first []share.Entry) {
			now := time.Now().UnixMilli()
			if first == nil && now-last.Load() < 250 { // 条数最多每 0.25 秒报告一次
				return
			}
			last.Store(now)
			sink.ListProgress(ListProgress{SessionID: sid, DirID: dirID, Loaded: loaded, Total: total, Entries: first})
		})
	}
	entries, err := s.sess.List(ctx, dirID)
	if entries == nil {
		entries = []share.Entry{}
	}
	return entries, err
}

// ListShareTree 把几个文件夹连同下面每一层一次读完（网盘文件搜索：没点开过的文件夹也要能搜到）。
func (c *Core) ListShareTree(ctx context.Context, sid string, dirIDs []string) (TreeResult, error) {
	ctx = c.captchaContext(ctx)
	s, err := c.session(sid)
	if err != nil {
		return TreeResult{}, err
	}
	return c.listTree(ctx, sid, s.sess, dirIDs)
}

// AddShareTasks 把选中的文件和文件夹（会展开成里面的所有文件）加入下载队列，
// 并在 saveDir 下按分享里的目录结构保存。
func (c *Core) AddShareTasks(ctx context.Context, sid string, entries []share.Entry, saveDir string) (AddResult, error) {
	return c.SubmitShareTasks(ctx, sid, entries, saveDir, "")
}

func (c *Core) SubmitShareTasks(ctx context.Context, sid string, entries []share.Entry, saveDir, repeat string) (AddResult, error) {
	ctx = c.captchaContext(ctx)
	res := AddResult{Added: []queue.TaskView{}, Errors: []string{}}
	s, err := c.session(sid)
	if err != nil {
		return res, err
	}
	if note := s.sess.DownloadNote(); note != "" {
		return res, errors.New(note)
	}
	if strings.TrimSpace(saveDir) == "" {
		saveDir = c.Queue.Settings().DownloadDir
	}

	files, err := c.collectFiles(ctx, sid, s.sess, entries)
	if err != nil {
		return res, err
	}
	if b, ok := s.sess.(share.Bundler); ok { // BT 种子：勾选的文件合成一个任务
		name, size, src, err := b.Bundle(files)
		if err != nil {
			return res, err
		}
		key := submissionKey(s.link.Provider, "", string(src), saveDir, nil)
		err = c.submit(ctx, &res, key, repeat, func() []queue.AddRequest {
			return []queue.AddRequest{{Provider: s.link.Provider, Source: src, Name: name, NameFixed: true,
				SaveDir: saveDir, Size: size, Files: len(files)}}
		})
		return res, err
	}

	key := submissionKey(s.link.Provider, c.shareOwner(s.link.Provider), s.link.ID, saveDir, files)
	err = c.submit(ctx, &res, key, repeat, func() []queue.AddRequest {
		reqs := make([]queue.AddRequest, 0, len(files))
		for _, f := range files {
			src, err := s.sess.TaskSource(f)
			if err != nil {
				res.Errors = append(res.Errors, fmt.Sprintf("%s：%v", f.Name, err))
				continue
			}
			reqs = append(reqs, queue.AddRequest{
				Provider:  s.link.Provider,
				Source:    src,
				Name:      f.Name,
				NameFixed: true,
				SaveDir:   localDir(saveDir, f.Path),
				Root:      saveDir,
				Size:      f.Size,
			})
		}
		return reqs
	})
	return res, err
}

// AddTelegramTasks 把 Telegram 频道里选中的文件（扫描结果里的 ID）加入下载队列，保存到 saveDir。
func (c *Core) AddTelegramTasks(sid string, ids []string, saveDir string) (AddResult, error) {
	return c.SubmitTelegramTasks(context.Background(), sid, ids, saveDir, "")
}

func (c *Core) SubmitTelegramTasks(ctx context.Context, sid string, ids []string, saveDir, repeat string) (AddResult, error) {
	res := AddResult{Added: []queue.TaskView{}, Errors: []string{}}
	if strings.TrimSpace(saveDir) == "" {
		saveDir = c.Queue.Settings().DownloadDir
	}
	if len(ids) > maxFilesPerAdd {
		return res, fmt.Errorf("一次最多添加 %d 个文件", maxFilesPerAdd)
	}
	reqs, errs, err := c.Telegram.TaskRequests(sid, ids, saveDir)
	if err != nil {
		return res, err
	}
	res.Errors = append(res.Errors, errs...)
	var uid int64
	if u := c.Telegram.Status().User; u != nil {
		uid = u.ID
	}
	key, err := telegramKey(uid, saveDir, reqs)
	if err != nil {
		return res, err
	}
	err = c.submit(ctx, &res, key, repeat, func() []queue.AddRequest { return reqs })
	return res, err
}

// localDir 按文件在分享里的相对路径算出本地保存目录（每一级目录名都清理非法字符，防止跳出 saveDir）。
func localDir(saveDir, relPath string) string {
	dir := saveDir
	// 不能用 path.Dir：它会把 “..” 当成上一级目录处理掉。这里按原样逐级切分，每一级单独清理。
	parts := strings.Split(relPath, "/")
	for _, part := range parts[:len(parts)-1] {
		if part == "" || part == "." {
			continue
		}
		dir = filepath.Join(dir, fsutil.SanitizeName(part))
	}
	return dir
}

// ShareDownloadNote 重新检查分享能否下载（例如刚登录完）。为空表示可以下载。
func (c *Core) ShareDownloadNote(sid string) (string, error) {
	s, err := c.session(sid)
	if err != nil {
		return "", err
	}
	return s.sess.DownloadNote(), nil
}

// StageNote 是下载前的提醒：要不要先临时转存到自己网盘、空间够不够。
type StageNote struct {
	Text  string `json:"text"`
	Warn  bool   `json:"warn"`  // 有文件下不了（或者下不全）
	Login bool   `json:"login"` // 登录以后就能下：界面在旁边放一个登录按钮
}

// 网盘剩余空间多久重新查一次（勾选变了会反复问，不用每次都查）。
const stageTTL = time.Minute

// ShareStageNote 按勾选的文件（大小和整个勾上的文件夹数）写下载前的提醒；不用提醒时 Text 为空。
func (c *Core) ShareStageNote(ctx context.Context, sid string, sizes []int64, folders int) (StageNote, error) {
	s, err := c.session(sid)
	if err != nil {
		return StageNote{}, err
	}
	st, ok := s.sess.(share.Stager)
	if !ok {
		return StageNote{}, nil
	}
	s.stageMu.Lock()
	defer s.stageMu.Unlock()
	if err := ctx.Err(); err != nil { // 等上一轮查空间时已经取消。
		return StageNote{}, err
	}
	provider := s.link.Provider
	if note := s.sess.DownloadNote(); note != "" {
		// 打开分享后才确认过期：原卡片还没显示重新登录入口。
		return StageNote{Text: note, Warn: true, Login: true}, nil
	}
	owner, asked := c.shareOwner(provider), c.askedAt(provider)
	var busy int64
	if r := c.stagers[provider]; r != nil {
		busy = r.StagedBytes()
	}
	if time.Since(s.stageAt) > stageTTL || busy != s.stage.Busy || s.stage.Login != "" || s.stageOwner != owner || s.stageAsked != asked {
		stage, err := st.Stage(ctx)
		if ctx.Err() != nil {
			return StageNote{}, ctx.Err()
		}
		if errors.Is(err, account.ErrExpired) && owner == c.shareOwner(provider) && asked == c.askedAt(provider) {
			// 容量接口可能拿的是旧登录。沿用下载失败时的二次确认，不凭网络错误或文字判断。
			c.loginRefused(provider)
			asked = c.askedAt(provider)
		}
		if ctx.Err() != nil {
			return StageNote{}, ctx.Err()
		}
		if owner != c.shareOwner(provider) {
			return StageNote{}, nil // 查询途中换了账号，不显示旧账号的空间。
		}
		if c.accounts.Expired(provider) && stage.Login == "" {
			s.stageAt = time.Time{}
			if note := s.sess.DownloadNote(); note != "" {
				return StageNote{Text: note, Warn: true, Login: true}, nil
			}
			// PikPak 即使过期也能下载一部分文件，仍由它按所选文件决定是否提示。
			stage, err = st.Stage(ctx)
		}
		if err != nil { // 查不到剩余空间：照样说明要转存，只是不说剩多少
			log.Printf("查询网盘剩余空间失败（%s）：%v", provider, err)
		}
		stage.Busy = busy
		s.stage, s.stageAt = stage, time.Now()
		s.stageOwner, s.stageAsked = owner, asked
	}
	var n StageNote
	n.Text, n.Warn = s.stage.Note(sizes, folders)
	n.Login = s.stage.Login != "" && n.Text != ""
	return n, nil
}

// CloseShare 丢弃解析结果。
func (c *Core) CloseShare(sid string) {
	c.mu.Lock()
	delete(c.sessions, sid)
	c.mu.Unlock()
}

func (c *Core) gcLoop() {
	tk := time.NewTicker(5 * time.Minute)
	defer tk.Stop()
	for {
		select {
		case <-c.stop:
			return
		case <-tk.C:
			c.mu.Lock()
			for id, s := range c.sessions {
				if time.Since(s.lastUsed) > sessionTTL {
					delete(c.sessions, id)
				}
			}
			c.mu.Unlock()
		}
	}
}

func newID() string {
	var b [8]byte
	_, _ = rand.Read(b[:])
	return hex.EncodeToString(b[:])
}
