// pan-engine：网盘下载核心的后台进程，给电脑版界面（Python）用。
//
// 用法：pan-engine.exe -data <数据目录> -download <默认下载目录>
//
// 通信（UTF-8，一行一个 JSON）：
//
//	标准输入：请求 {"id":1,"method":"openShare","params":{...}}（id 为 0 表示不需要回复）
//	标准输出：回复 {"id":1,"result":...} 或 {"id":1,"error":"...","code":"..."}；
//	          事件 {"event":"ready"|"tasks"|"progress"|"addProgress"|"listProgress"|"tgScanProgress"|"captcha"|"fatal","data":...}
//	标准错误：日志
//
// 标准输入关闭（界面退出或崩溃）时保存进度后退出；也可以发 shutdown 请求。
// 业务逻辑都在 internal/core（和原来的 PanDL 网盘下载器同一套），这里只做转发。
// Telegram 频道（tg 开头的方法）在 internal/provider/telegram，下载也走同一个队列。
package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"os"
	"path/filepath"
	"runtime"
	"sync"
	"time"

	"pandl/internal/config"
	"pandl/internal/core"
	"pandl/internal/engine"
	"pandl/internal/problem"
	"pandl/internal/provider/telegram"
	"pandl/internal/queue"
	"pandl/internal/share"
)

const version = "1.1.0"

func main() {
	dataDir := flag.String("data", "", "保存任务、账号和设置的目录")
	downloadDir := flag.String("download", "", "默认下载目录")
	appVersion := flag.String("app-version", "", "软件版本（Telegram 的「设备」列表里显示）")
	flag.Parse()
	log.SetOutput(os.Stderr)
	log.SetFlags(log.Ltime)

	out := &writer{w: bufio.NewWriter(os.Stdout)}
	fatal := func(msg string) {
		out.send(event{Event: "fatal", Data: msg})
		os.Exit(2)
	}
	if *dataDir == "" {
		fatal("缺少 -data 参数")
	}
	if *downloadDir == "" {
		home, _ := os.UserHomeDir()
		*downloadDir = filepath.Join(home, "Downloads")
	}
	if err := os.MkdirAll(*dataDir, 0o755); err != nil {
		fatal("无法创建数据目录：" + err.Error())
	}
	unlock, err := lockDir(*dataDir)
	if err != nil {
		fatal("网盘下载数据正被另一个窗口使用，请先关闭它")
	}
	defer unlock()

	prot, err := keyProtectorFromEnv()
	if err != nil {
		fatal("账号加密密钥不对：" + err.Error())
	}
	bridge := newBridge(out)
	c, err := core.New(core.Options{
		Interactive: true,
		DataDir:     *dataDir,
		Defaults:    config.Defaults(*downloadDir),
		Events:      bridge,
		Protector:   prot, // nil = 本平台默认（Windows 为 DPAPI）
		AppVersion:  *appVersion,
	})
	if err != nil {
		fatal("网盘下载核心启动失败：" + err.Error())
	}
	c.Telegram.SetEvents(bridge)
	c.Start()
	s := &server{core: c, out: out, inflight: map[int64]context.CancelFunc{}}
	s.base, s.stop = context.WithCancel(context.Background())
	out.send(event{Event: "ready", Data: map[string]any{"version": version, "settings": c.Queue.Settings(), "loginWarning": c.LoginWarning, "cleanup": c.Queue.CleanupCounts()}})

	in := bufio.NewReaderSize(os.Stdin, 1<<20)
	for {
		line, err := in.ReadBytes('\n')
		if len(line) > 0 {
			var req request
			if jerr := json.Unmarshal(line, &req); jerr != nil {
				log.Printf("无法识别的请求：%v", jerr)
			} else if req.Method == "shutdown" {
				s.shutdown(bridge)
				out.send(reply{ID: req.ID, Result: true})
				return
			} else {
				s.handle(req)
			}
		}
		if err != nil {
			if !errors.Is(err, io.EOF) {
				log.Printf("读取请求失败：%v", err)
			}
			s.shutdown(bridge) // 界面已经退出：保存进度
			return
		}
	}
}

// ---------------------------------------------------------------- 输出

type reply struct {
	Code   string `json:"code,omitempty"`
	ID     int64  `json:"id"`
	Result any    `json:"result"`
	Error  string `json:"error,omitempty"`
}

type event struct {
	Event string `json:"event"`
	Data  any    `json:"data,omitempty"`
}

type writer struct {
	mu sync.Mutex
	w  *bufio.Writer
}

func (w *writer) send(v any) {
	b, err := json.Marshal(v)
	if err != nil {
		log.Printf("编码输出失败：%v", err)
		return
	}
	w.mu.Lock()
	defer w.mu.Unlock()
	w.w.Write(b)
	w.w.WriteByte('\n')
	w.w.Flush()
}

// ---------------------------------------------------------------- 请求

type request struct {
	ID     int64           `json:"id"`
	Method string          `json:"method"`
	Params json.RawMessage `json:"params"`
	SendBy int64           `json:"sendBy,omitempty"` // 同机客户端发送截止时间（Unix 毫秒），0 兼容原协议
}

// params 是所有方法参数的并集（各方法只用到其中几个）。
type params struct {
	Text       string           `json:"text"`
	Link       share.Link       `json:"link"`
	Pwd        string           `json:"pwd"`
	SessionID  string           `json:"sessionId"`
	DirID      string           `json:"dirId"`
	Entries    []share.Entry    `json:"entries"`
	SaveDir    string           `json:"saveDir"`
	Provider   string           `json:"provider"`
	LoginID    string           `json:"loginId"`
	QRID       string           `json:"qrId"`
	Token      string           `json:"token"`
	ID         string           `json:"id"`
	IDs        []string         `json:"ids"`
	DeleteFile bool             `json:"deleteFile"`
	Force      bool             `json:"force"`
	Code       string           `json:"code"`
	Settings   *config.Settings `json:"settings"`
	Request    int64            `json:"request"`
	Sizes      []int64          `json:"sizes"`
	Folders    int              `json:"folders"`
	// 下载重复时，仅明确同意再下一份才回传之前的批次编号。
	RepeatBatch string `json:"repeatBatch"`
	// Telegram
	URL      string `json:"url"`
	Kind     string `json:"kind"`
	Limit    int    `json:"limit"`
	Phone    string `json:"phone"`
	Password string `json:"password"`
	APIID    int    `json:"apiId"`
	APIHash  string `json:"apiHash"`
	Proxy    string `json:"proxy"`
}

type server struct {
	core         *core.Core
	out          *writer
	base         context.Context
	stop         context.CancelFunc
	mu           sync.Mutex
	inflight     map[int64]context.CancelFunc
	wg           sync.WaitGroup
	once         sync.Once
	settingsDone chan struct{} // 收请求的线程维护，按收到的顺序写入和读取设置
}

func (s *server) handle(req request) {
	// 读取下一行前就要能找到这条请求。否则同一批到达的 cancel 会先于后台登记。
	if req.SendBy > 0 && time.Now().UnixMilli() >= req.SendBy {
		s.reply(req.ID, nil, errors.New("网盘指令已过期，请核对任务状态后重试"))
		return
	}
	ctx, cancel := context.WithCancel(s.base)
	if req.ID != 0 {
		s.mu.Lock()
		s.inflight[req.ID] = cancel
		s.mu.Unlock()
	}
	if methods[req.Method].inline {
		s.run(ctx, cancel, req)
		return
	}
	var previous, done chan struct{}
	if req.Method == "saveSettings" || req.Method == "getSettings" {
		previous, done = s.settingsDone, make(chan struct{})
		s.settingsDone = done
	}
	s.wg.Add(1)
	go func() {
		defer s.wg.Done()
		if done != nil {
			defer close(done)
		}
		if previous != nil {
			<-previous
		}
		s.run(ctx, cancel, req)
	}()
}

func (s *server) run(ctx context.Context, cancel context.CancelFunc, req request) {
	defer cancel()
	if req.ID != 0 {
		defer func() {
			s.mu.Lock()
			delete(s.inflight, req.ID)
			s.mu.Unlock()
		}()
	}
	if err := ctx.Err(); err != nil {
		s.reply(req.ID, nil, err)
		return
	}
	var p params
	if len(req.Params) > 0 {
		if err := json.Unmarshal(req.Params, &p); err != nil {
			s.reply(req.ID, nil, fmt.Errorf("参数格式不对：%w", err))
			return
		}
	}
	var res any
	err := engine.Guard("引擎请求", func() error {
		if err := ctx.Err(); err != nil {
			return err
		}
		var err error
		res, err = s.dispatch(ctx, req.Method, p)
		return err
	})
	s.reply(req.ID, res, err)
}

func (s *server) reply(id int64, res any, err error) {
	if id == 0 {
		return
	}
	if err != nil {
		shown := engine.Friendly(err)
		if shown != err {
			log.Printf("网络出错：%v", err)
		}
		msg := shown.Error()
		if errors.Is(err, context.Canceled) {
			msg = "已取消"
		}
		s.out.send(reply{ID: id, Error: msg, Code: problem.Code(shown)})
		return
	}
	s.out.send(reply{ID: id, Result: res})
}

// 快速请求按收到的顺序直接执行（先暂停再继续不能乱），慢请求放到后台。
// shutdown 由读取循环处理，要等已经接收的请求结束。
type method struct {
	inline bool
	run    func(*server, context.Context, params) (any, error)
}

var methods = map[string]method{
	"ping": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) {
		return version, nil
	}},
	"debugStacks": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) { // 排查卡住的问题：返回所有 goroutine 的调用栈
		buf := make([]byte, 4<<20)
		return string(buf[:runtime.Stack(buf, true)]), nil
	}},
	"cancel": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) { // 取消一个还在进行的请求（例如关掉了还在读取的分享）
		s.mu.Lock()
		cancel := s.inflight[p.Request]
		s.mu.Unlock()
		if cancel != nil {
			cancel()
		}
		return nil, nil
	}},

	// 链接识别与分享解析
	"detect": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.Detect(p.Text), nil
	}},
	"openShare": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.OpenShare(ctx, p.Link, p.Pwd)
	}},
	"listDir": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.ListShareDir(ctx, p.SessionID, p.DirID)
	}},
	"listTree": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.ListShareTree(ctx, p.SessionID, p.IDs)
	}},
	"addShareTasks": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.SubmitShareTasks(ctx, p.SessionID, p.Entries, p.SaveDir, p.RepeatBatch)
	}},
	"closeShare": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) {
		s.core.CloseShare(p.SessionID)
		return nil, nil
	}},
	"downloadNote": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.ShareDownloadNote(p.SessionID)
	}},
	"stageNote": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.ShareStageNote(ctx, p.SessionID, p.Sizes, p.Folders)
	}},

	// 账号
	"accounts": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.Accounts(), nil
	}},
	"startQR": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.StartQRLogin(ctx, p.Provider)
	}},
	"pollQR": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.PollQRLogin(ctx, p.Provider, p.QRID)
	}},
	"loginToken": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.LoginWithToken(ctx, p.Provider, p.Token)
	}},
	"refreshAccount": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) { // 问网盘登录还有没有效（expired）；10 分钟内问过的不再问，force 除外
		return s.core.RefreshAccount(ctx, p.Provider, p.Force)
	}},
	"logout": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) {
		return nil, s.core.Logout(p.Provider)
	}},

	// 下载队列
	"listTasks": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.Queue.List(), nil
	}},
	"pause": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) {
		return nil, s.core.Queue.Pause(p.ID)
	}},
	"resume": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) {
		return nil, s.core.Queue.Resume(p.ID)
	}},
	"pauseMany": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) {
		if p.Provider != "" {
			return nil, s.core.AfterLogin(p.Provider, p.LoginID, p.IDs, true)
		}
		return nil, each(p.IDs, s.core.Queue.Pause)
	}},
	"resumeMany": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) {
		if p.Provider != "" {
			return nil, s.core.AfterLogin(p.Provider, p.LoginID, p.IDs, false)
		}
		return nil, each(p.IDs, s.core.Queue.Resume)
	}},
	"removeMany": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.Queue.RemoveManyWithReport(ctx, p.IDs, p.DeleteFile)
	}},
	"pauseAll": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) {
		s.core.Queue.PauseAll()
		return nil, nil
	}},
	"resumeAll": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) {
		s.core.Queue.ResumeAll()
		return nil, nil
	}},
	"clearCompleted": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) {
		s.core.Queue.ClearCompleted()
		return nil, nil
	}},
	"retryFailed": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.Queue.RetryFailed(), nil
	}},
	"getSettings": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.Queue.Settings(), nil
	}},
	"saveSettings": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) {
		if p.Settings == nil {
			return nil, errors.New("缺少设置")
		}
		return s.core.Queue.UpdateSettings(*p.Settings)
	}},

	// 验证码
	"pendingCaptchas": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.PendingCaptchas(), nil
	}},
	"submitCaptcha": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) {
		return nil, s.core.SubmitCaptcha(p.ID, p.Code)
	}},
	"cancelCaptcha": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) {
		return nil, s.core.CancelCaptcha(p.ID)
	}},
	"refreshCaptcha": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) {
		return nil, s.core.RefreshCaptcha(p.ID)
	}},

	// Telegram
	"tgStatus": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.Telegram.Status(), nil
	}},
	"tgConfig": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) { // 连接 Telegram 和国外网盘（Mega、PikPak）用的代理（界面算好的：自己填的代理，或者系统代理）
		s.core.Telegram.SetProxy(p.Proxy)
		return nil, engine.SetAbroadProxy(p.Proxy)
	}},
	"tgSetApi": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) {
		if err := s.core.Telegram.SetAPI(ctx, p.APIID, p.APIHash); err != nil {
			return nil, err
		}
		return s.core.Telegram.Status(), nil
	}},
	"tgDetect": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) {
		links := telegram.FindLinks(p.Text)
		if links == nil {
			links = []telegram.Link{}
		}
		return links, nil
	}},

	// 登录
	"tgLoginQR": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.Telegram.StartQR(ctx)
	}},
	"tgLoginState": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.Telegram.LoginState(), nil
	}},
	"tgSendCode": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.Telegram.SendCode(ctx, p.Phone)
	}},
	"tgResendCode": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.Telegram.ResendCode(ctx)
	}},
	"tgSignIn": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.Telegram.SignIn(ctx, p.Code)
	}},
	"tgPassword": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.Telegram.Password(ctx, p.Password)
	}},
	"tgCancelLogin": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) {
		s.core.Telegram.CancelLogin()
		return nil, nil
	}},
	"tgLogout": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) {
		return nil, s.core.Telegram.Logout(ctx)
	}},

	// 频道
	"tgDialogs": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.Telegram.Dialogs(ctx)
	}},
	"tgOpen": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) {
		l, ok := telegram.ParseLink(p.URL)
		if !ok {
			return nil, errors.New("不是 Telegram 频道 / 消息链接")
		}
		return s.core.Telegram.Open(ctx, l)
	}},
	"tgScan": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.Telegram.Scan(ctx, p.SessionID, p.Kind, p.Limit)
	}},
	"tgThumbs": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.Telegram.Thumbs(ctx, p.SessionID, p.IDs)
	}},
	"tgDownload": {inline: false, run: func(s *server, ctx context.Context, p params) (any, error) {
		return s.core.SubmitTelegramTasks(ctx, p.SessionID, p.IDs, p.SaveDir, p.RepeatBatch)
	}},
	"tgClose": {inline: true, run: func(s *server, ctx context.Context, p params) (any, error) {
		s.core.Telegram.CloseSession(p.SessionID)
		return nil, nil
	}},
}

func (s *server) dispatch(ctx context.Context, name string, p params) (any, error) {
	m, ok := methods[name]
	if !ok {
		return nil, fmt.Errorf("未知的方法：%s", name)
	}
	return m.run(s, ctx, p)
}

// each 对每个任务执行操作，返回第一个错误（任务已不存在之类的不影响其它任务）。
func each(ids []string, fn func(string) error) error {
	var first error
	for _, id := range ids {
		if err := fn(id); err != nil && first == nil {
			first = err
		}
	}
	return first
}

func (s *server) shutdown(b *bridge) {
	s.once.Do(func() {
		s.stop() // 取消还在进行的解析请求
		s.core.Close()
		b.close()
	})
}

// ---------------------------------------------------------------- 事件（合并后发给界面）

// tasksChanged 是合并后的一批任务变化：一次添加几千个文件时界面也不会卡。
type tasksChanged struct {
	Updated []queue.TaskView `json:"updated"`
	Removed []string         `json:"removed"`
}

type bridge struct {
	out      *writer
	mu       sync.Mutex
	index    map[string]int
	updated  []queue.TaskView
	removed  []string
	gone     map[string]bool
	progress *queue.Progress
	addProg  *core.AddProgress
	listProg map[string]core.ListProgress     // 文件夹 → 读取进度（只留最新的）
	scanProg map[string]telegram.ScanProgress // Telegram 频道的分类 → 扫描进度（只留最新的）
	captcha  bool
	wake     chan struct{}
	quit     chan struct{}
	done     chan struct{}
}

func newBridge(out *writer) *bridge {
	b := &bridge{out: out, index: map[string]int{}, gone: map[string]bool{},
		wake: make(chan struct{}, 1), quit: make(chan struct{}), done: make(chan struct{})}
	go b.loop()
	return b
}

func (b *bridge) loop() {
	defer close(b.done)
	for {
		select {
		case <-b.wake:
		case <-b.quit:
			b.flush()
			return
		}
		b.flush()
		select { // 这段时间里的事件合并到下一批
		case <-b.quit:
			b.flush()
			return
		case <-timeAfter():
		}
	}
}

func (b *bridge) signal() {
	select {
	case b.wake <- struct{}{}:
	default:
	}
}

func (b *bridge) flush() {
	b.mu.Lock()
	changed := tasksChanged{Updated: b.updated, Removed: b.removed}
	progress, addProg, listProg, scanProg, captcha := b.progress, b.addProg, b.listProg, b.scanProg, b.captcha
	b.index, b.gone = map[string]int{}, map[string]bool{}
	b.updated, b.removed, b.progress, b.addProg, b.listProg, b.scanProg, b.captcha = nil, nil, nil, nil, nil, nil, false
	b.mu.Unlock()
	if len(changed.Updated) > 0 || len(changed.Removed) > 0 {
		if changed.Updated == nil {
			changed.Updated = []queue.TaskView{}
		}
		if changed.Removed == nil {
			changed.Removed = []string{}
		}
		b.out.send(event{Event: "tasks", Data: changed})
	}
	if progress != nil {
		b.out.send(event{Event: "progress", Data: progress})
	}
	if addProg != nil {
		b.out.send(event{Event: "addProgress", Data: addProg})
	}
	for _, p := range listProg {
		b.out.send(event{Event: "listProgress", Data: p})
	}
	for _, p := range scanProg {
		b.out.send(event{Event: "tgScanProgress", Data: p})
	}
	if captcha {
		b.out.send(event{Event: "captcha"})
	}
}

func (b *bridge) TaskUpdated(v queue.TaskView) {
	b.mu.Lock()
	if !b.gone[v.ID] {
		if i, ok := b.index[v.ID]; ok {
			b.updated[i] = v
		} else {
			b.index[v.ID] = len(b.updated)
			b.updated = append(b.updated, v)
		}
	}
	b.mu.Unlock()
	b.signal()
}

func (b *bridge) TaskRemoved(id string) {
	b.mu.Lock()
	if !b.gone[id] {
		b.gone[id] = true
		b.removed = append(b.removed, id)
		if i, ok := b.index[id]; ok { // 同一批里先更新后删除：只发删除
			b.updated = append(b.updated[:i], b.updated[i+1:]...)
			delete(b.index, id)
			for k, j := range b.index {
				if j > i {
					b.index[k] = j - 1
				}
			}
		}
	}
	b.mu.Unlock()
	b.signal()
}

func (b *bridge) Progress(p queue.Progress) {
	b.mu.Lock()
	b.progress = &p
	b.mu.Unlock()
	b.signal()
}

func (b *bridge) AddProgress(p core.AddProgress) {
	b.mu.Lock()
	b.addProg = &p
	b.mu.Unlock()
	b.signal()
}

// ListProgress：带着第一页内容的那次马上发（不能被后面的进度覆盖掉），之后的条数合并到下一批。
func (b *bridge) ListProgress(p core.ListProgress) {
	if len(p.Entries) > 0 {
		b.out.send(event{Event: "listProgress", Data: p})
		return
	}
	b.mu.Lock()
	if b.listProg == nil {
		b.listProg = map[string]core.ListProgress{}
	}
	b.listProg[p.SessionID+"\x00"+p.DirID] = p
	b.mu.Unlock()
	b.signal()
}

// ScanProgress：Telegram 频道「扫描全部」的进度（合并到下一批）。
func (b *bridge) ScanProgress(p telegram.ScanProgress) {
	b.mu.Lock()
	if b.scanProg == nil {
		b.scanProg = map[string]telegram.ScanProgress{}
	}
	b.scanProg[p.SessionID+"\x00"+p.Kind] = p
	b.mu.Unlock()
	b.signal()
}

func (b *bridge) CaptchaAsked() {
	b.mu.Lock()
	b.captcha = true
	b.mu.Unlock()
	b.signal()
}

func (b *bridge) close() {
	select {
	case <-b.quit:
	default:
		close(b.quit)
	}
	<-b.done
}
