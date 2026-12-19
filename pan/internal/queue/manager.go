package queue

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"pandl/internal/account"
	"pandl/internal/config"
	"pandl/internal/engine"
	"pandl/internal/fsutil"
	"pandl/internal/problem"
	"pandl/internal/provider/staging"
	"pandl/internal/share"
)

var (
	errPause    = errors.New("用户暂停")
	errShutdown = errors.New("程序退出")
	// ErrNotFound 表示任务不存在。
	ErrNotFound = errors.New("任务不存在")
)

type removeCause struct{ deleteFile bool }

func (removeCause) Error() string { return "用户删除" }

// Options 是创建 Manager 的参数。
type Options struct {
	CaptchaHandler engine.CaptchaHandler
	DataDir        string          // 保存任务列表和设置的目录
	Defaults       config.Settings // 默认设置
	Events         EventSink
	// OnExpired 在下载、清理临时文件时网盘说登录已失效后调用（在单独的 goroutine 里），可以为 nil。
	OnExpired func(provider string)
}

// Manager 管理所有下载任务。所有方法都可以并发调用。
type Manager struct {
	captchaHandler engine.CaptchaHandler
	dataDir        string
	defaults       config.Settings
	events         EventSink
	onExpired      func(provider string)
	client         *http.Client
	limiter        *engine.RateLimiter // 走引擎的下载共用
	ownLimiters    []SpeedLimiter      // 自己下载数据的平台（BT 种子）
	ownRate        int64               // 现在分给它们的限速

	filesMu        sync.Mutex // 选名、改名、移除共用；不可拿着 mu 等它
	settingsMu     sync.Mutex
	submitMu       sync.Mutex // 只串行化同一队列的查重和建单，目录遍历和联网不占用它
	mu             sync.Mutex
	settings       config.Settings
	resolvers      map[string]Resolver
	tasks          map[string]*Task
	order          []string
	jobs           map[string]*job
	timers         map[string]*time.Timer
	allowFresh     bool      // 多条连接超时时，每轮仅放行一个新来源
	networkOK      time.Time // 最近一次取到数据
	afterFunc      func(time.Duration, func()) *time.Timer
	cleanups       []Cleanup // 失败待重试的善后工作（例如删除网盘里的临时文件）
	cleanupRunning bool      // 正在重试的清理记录仍留在 cleanups，防止崩溃丢失
	started        bool
	closed         bool
	closeOnce      sync.Once
	closeDone      chan struct{}
	saveClosed     bool
	bg             sync.WaitGroup  // 后台善后协程
	bgCtx          context.Context // 善后时问网盘用：退出时最多再等 closeGrace 就取消
	bgCancel       context.CancelFunc

	saveCh      chan struct{} // 通知后台协程“有修改要存盘”
	saveMu      sync.Mutex    // 串行写 tasks.json，不能拿着 mu 等它
	generation  uint64        // 每次修改递增，写入期间的新修改不能被提前确认
	dirty       bool          // 有还没存盘的修改
	saverDone   chan struct{}
	stopTick    chan struct{}
	tickDone    chan struct{}
	wg          sync.WaitGroup
	lastRunning int // 只在计时器协程里使用
}

type job struct {
	done          chan struct{} // 等待下载退出和文件清理结束
	removal       []RemovalItem // 只在 done 关闭后读取
	cancel        context.CancelCauseFunc
	dl            *engine.Download
	writing       atomic.Bool // 当前引擎已核过实际写入句柄，才可以更新文件归属
	received      atomic.Int64
	meter         speedMeter
	speed         int64
	phase         string
	own           bool // 平台自己下载（BT），不走引擎；这两个由 m.mu 保护
	peers         int  // 平台自己下载时连着的节点数
	offline       bool // 断网后由原任务重试；重新收到数据或任务结束时释放调度
	beforeOffline int64
	slow          slowMeter
}

// New 创建队列，并从 DataDir 读取上次保存的任务和设置。调用 Start 后才会开始下载。
func New(opts Options) (*Manager, error) {
	if opts.DataDir == "" {
		return nil, errors.New("DataDir 不能为空")
	}
	if err := os.MkdirAll(opts.DataDir, 0o755); err != nil {
		return nil, fmt.Errorf("无法创建数据目录：%w", err)
	}
	m := &Manager{
		captchaHandler: opts.CaptchaHandler,
		dataDir:        opts.DataDir,
		defaults:       opts.Defaults,
		events:         opts.Events,
		onExpired:      opts.OnExpired,
		resolvers:      map[string]Resolver{},
		tasks:          map[string]*Task{},
		jobs:           map[string]*job{},
		timers:         map[string]*time.Timer{},
		afterFunc:      time.AfterFunc,
		saveCh:         make(chan struct{}, 1),
		saverDone:      make(chan struct{}),
		stopTick:       make(chan struct{}),
		tickDone:       make(chan struct{}),
	}
	if m.events == nil {
		m.events = nopSink{}
	}
	m.bgCtx, m.bgCancel = context.WithCancel(context.Background())

	s := opts.Defaults
	if err := readSaved(m.settingsPath(), func(obj map[string]json.RawMessage) bool {
		ok := true
		for k, v := range obj {
			next := s
			field, _ := json.Marshal(map[string]json.RawMessage{k: v})
			if string(v) == "null" || json.Unmarshal(field, &next) != nil {
				ok = false
				continue
			}
			s = next
		}
		return ok
	}); err != nil {
		m.bgCancel()
		return nil, err
	}
	s.Normalize(opts.Defaults)
	m.settings = s

	client, err := engine.NewHTTPClient(s.Proxy)
	if err != nil {
		log.Printf("代理设置无效，不使用代理：%v", err)
		client, _ = engine.NewHTTPClient("")
	}
	m.client = client
	m.ownRate = s.SpeedLimitKB * 1024
	m.limiter = engine.NewRateLimiter(m.ownRate)

	if err := readSaved(m.tasksPath(), m.loadTasks); err != nil {
		m.bgCancel()
		return nil, err
	}
	return m, nil
}

// Register 注册一个平台的地址解析器。
func (m *Manager) Register(provider string, r Resolver) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.resolvers[provider] = r
	if l, ok := r.(SpeedLimiter); ok {
		m.ownLimiters = append(m.ownLimiters, l)
		l.SetSpeedLimit(m.ownRate)
	}
}

// Client 返回下载用的 HTTP 客户端（平台适配器可以共用）。
func (m *Manager) Client() *http.Client { return m.client }

// Start 开始调度下载。
func (m *Manager) Start() {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.started || m.closed {
		return
	}
	m.started = true
	go m.saver()
	go m.tickLoop()
	m.scheduleLocked()
	// 启动时重试上次没做完的善后。共享目录的副本只能按保存的转存回执处理。
	m.startCleanupsLocked(cleanupOnStart)
	m.sweepLocked()
}

// closeGrace：退出时正在清理的网盘临时文件最多再等这么久，没清完的下次启动再清。连不上网盘时不能让用户干等。
var closeGrace = 3 * time.Second

// Close 停止所有下载（下次启动会自动继续），并把状态保存到磁盘。
func (m *Manager) Close() {
	m.closeOnce.Do(func() {
		m.closeDone = make(chan struct{})
		go m.shutdown()
	})
	select {
	case <-m.closeDone:
	case <-time.After(5500 * time.Millisecond):
		log.Print("退出时保存或停止下载超时")
	}
}

func (m *Manager) shutdown() {
	defer close(m.closeDone)
	deadline := time.Now().Add(5 * time.Second)
	m.mu.Lock()
	m.closed = true
	started := m.started
	// 先写一份可恢复的快照，不能指望每个下载、网盘清理都来得及正常收尾。
	m.dirty = true
	m.generation++
	m.mu.Unlock()
	_ = m.flush()
	m.mu.Lock()
	for _, j := range m.jobs {
		j.cancel(errShutdown)
	}
	for id, t := range m.timers {
		t.Stop()
		delete(m.timers, id)
	}
	m.mu.Unlock()

	giveUp := time.AfterFunc(closeGrace, m.bgCancel)
	drained := make(chan struct{})
	go func() {
		m.wg.Wait() // 下载结束后才不会再追加清理工作
		m.bg.Wait()
		close(drained)
	}()
	select {
	case <-drained:
	case <-time.After(time.Until(deadline)):
		log.Print("仍有下载或清理未结束，保留进度供下次启动恢复")
	}
	giveUp.Stop()
	m.bgCancel()
	if started {
		close(m.stopTick)
		<-m.tickDone
	}
	m.mu.Lock()
	data := m.marshalLocked()
	m.saveClosed = true
	m.mu.Unlock()
	if started {
		close(m.saveCh)
		<-m.saverDone
	}
	if data != nil {
		m.saveMu.Lock() // 停止接收写入以后，串行写最后一份快照。
		if err := fsutil.WriteFileAtomic(m.tasksPath(), data); err != nil {
			log.Printf("保存任务列表失败：%v", err)
		}
		m.saveMu.Unlock()
	}
}

// Add 添加一个下载任务。
func (m *Manager) Add(req AddRequest) (TaskView, error) {
	added, errs := m.AddBatch([]AddRequest{req})
	if errs[0] != nil {
		return TaskView{}, errs[0]
	}
	return added[0], nil
}

// AddBatch 一次添加多个任务（比逐个 Add 快很多）。errs 和 reqs 一一对应，成功的为 nil。
func (m *Manager) AddBatch(reqs []AddRequest) (added []TaskView, errs []error) {
	return m.addBatch(reqs, "")
}

// Submit 只有明确指定了上次看到的批次，才允许再次添加相同选择。确认本身重发也只建一批。
// 部分平台在构造任务来源时就会登记转存计划，所以必须先查重；build 只做本地转换。
func (m *Manager) Submit(ctx context.Context, key, repeat string, build func() []AddRequest) (added []TaskView, errs []error, duplicate string, err error) {
	m.submitMu.Lock()
	defer m.submitMu.Unlock()
	m.mu.Lock()
	var last string
	for i := len(m.order) - 1; i >= 0; i-- {
		if t := m.tasks[m.order[i]]; t.BatchKey == key && t.BatchID != "" {
			last = t.BatchID
			break
		}
	}
	m.mu.Unlock()
	if err := ctx.Err(); err != nil {
		return nil, nil, "", err
	}
	if repeat != last {
		if last == "" {
			return nil, nil, "", errors.New("原任务或选择已变，请重新核对后再下载")
		}
		if err := m.flush(); err != nil {
			return nil, nil, "", errors.New("这批任务已在下载列表，但暂时无法保存。请检查剩余空间")
		}
		return nil, nil, last, nil
	}
	added, errs = m.addBatch(build(), key)
	// 新任务可能全在排队，没有下载协程替它们存盘。成功回信前要能在重启后找回。
	if len(added) != 0 && m.flush() != nil {
		return added, errs, "", errors.New("任务已加入下载列表，但暂时无法保存。请检查剩余空间")
	}
	return added, errs, "", nil
}

func (m *Manager) addBatch(reqs []AddRequest, key string) (added []TaskView, errs []error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	errs = make([]error, len(reqs))
	start := len(m.order)
	for i, req := range reqs {
		errs[i] = m.addLocked(req)
	}
	ids := m.order[start:]
	for _, id := range ids {
		t := m.tasks[id]
		if key != "" {
			t.BatchID, t.BatchSize, t.BatchKey = ids[0], len(ids), key
		}
		v := m.viewLocked(t)
		m.events.TaskUpdated(v)
		added = append(added, v)
	}
	if len(added) > 0 {
		m.saveLocked()
		m.scheduleLocked()
	}
	return added, errs
}

func (m *Manager) addLocked(req AddRequest) error {
	if m.closed {
		return errors.New("程序正在退出")
	}
	if _, ok := m.resolvers[req.Provider]; !ok {
		return fmt.Errorf("不支持的平台：%s", req.Provider)
	}
	saveDir := strings.TrimSpace(req.SaveDir)
	if saveDir == "" {
		saveDir = m.settings.DownloadDir
	}
	t := &Task{
		ID:        newID(),
		Root:      req.Root,
		Provider:  req.Provider,
		Source:    req.Source,
		Name:      fsutil.SanitizeName(req.Name),
		NameFixed: req.NameFixed,
		SaveDir:   saveDir,
		Size:      req.Size,
		Status:    StatusQueued,
		Conns:     req.Conns,
		Files:     req.Files,
		CreatedAt: time.Now().UnixMilli(),
		State:     engine.State{Size: -1},
	}
	m.tasks[t.ID] = t
	m.order = append(m.order, t.ID)
	return nil
}

// List 按添加顺序返回所有任务。
func (m *Manager) List() []TaskView {
	m.mu.Lock()
	defer m.mu.Unlock()
	out := make([]TaskView, 0, len(m.order))
	sizes := make(map[string]int)
	for _, id := range m.order {
		v := m.viewLocked(m.tasks[id])
		if v.BatchID != "" {
			sizes[v.BatchID]++
		}
		out = append(out, v)
	}
	// 完整快照是权威列表，即使重开时某批只剩部分任务也能找回。
	for i := range out {
		out[i].BatchSize = sizes[out[i].BatchID]
	}
	return out
}

// Get 返回一个任务。
func (m *Manager) Get(id string) (TaskView, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	t := m.tasks[id]
	if t == nil {
		return TaskView{}, ErrNotFound
	}
	return m.viewLocked(t), nil
}

// Pause 暂停任务。
func (m *Manager) Pause(id string) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	t := m.tasks[id]
	if t == nil {
		return ErrNotFound
	}
	m.pauseLocked(t)
	m.scheduleLocked()
	return nil
}

func (m *Manager) pauseLocked(t *Task) {
	switch t.Status {
	case StatusRunning:
		if j := m.jobs[t.ID]; j != nil {
			j.phase = "正在暂停"
			j.cancel(errPause) // 状态在下载协程退出后变为“已暂停”
		}
	case StatusQueued:
		m.stopTimerLocked(t.ID)
		t.RetryAt = 0
		t.Status = StatusPaused
	case StatusFailed:
		if t.RetryAt == 0 {
			return
		}
		m.stopTimerLocked(t.ID)
		t.RetryAt = 0
		t.Status = StatusPaused
	default:
		return
	}
	m.saveLocked()
	m.events.TaskUpdated(m.viewLocked(t))
}

// Resume 继续已暂停的任务，或重试失败的任务。
func (m *Manager) Resume(id string) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	t := m.tasks[id]
	if t == nil {
		return ErrNotFound
	}
	if m.resumeLocked(t) {
		m.scheduleLocked()
	}
	return nil
}

func (m *Manager) resumeLocked(t *Task) bool {
	if t.Status != StatusPaused && t.Status != StatusFailed {
		return false
	}
	if t.Status == StatusFailed {
		t.AutoRetries = 0
	}
	m.stopTimerLocked(t.ID)
	t.Crashes = 0
	t.NetworkWaits = 0
	t.waitSince = time.Time{}
	t.Status = StatusQueued
	t.Error, t.NeedLogin, t.Code = "", false, ""
	t.RetryAt = 0
	m.saveLocked()
	m.events.TaskUpdated(m.viewLocked(t))
	return true
}

// Remove 删除任务。未完成的临时文件总是会删除；deleteFile 为 true 时连已下载完成的文件也删除。
func (m *Manager) Remove(id string, deleteFile bool) error {
	m.remove(id, deleteFile)
	return nil
}

func (m *Manager) remove(id string, deleteFile bool) (*job, []RemovalItem) {
	m.mu.Lock()
	defer m.mu.Unlock()
	t := m.tasks[id]
	if t == nil {
		return nil, nil
	}
	if j := m.jobs[id]; j != nil {
		j.phase = "正在删除"
		j.cancel(removeCause{deleteFile: deleteFile}) // 下载协程退出后再删文件
		return j, nil
	}
	m.stopTimerLocked(id)
	items := m.removeLocked(t, t.Status == StatusCompleted, deleteFile)
	m.scheduleLocked()
	return nil, items
}

// RemoveMany 先通知所有下载停止。等退出和保存都完成，界面才能移除批次。
func (m *Manager) RemoveMany(ctx context.Context, ids []string, deleteFile bool) error {
	_, err := m.RemoveManyWithReport(ctx, ids, deleteFile)
	return err
}

// RemoveManyWithReport 在原来的停止、清理、存盘约定上返回本机文件的实际处理结果。
func (m *Manager) RemoveManyWithReport(ctx context.Context, ids []string, deleteFile bool) (RemovalReport, error) {
	report := RemovalReport{Items: []RemovalItem{}}
	var waiting []*job
	seen := make(map[string]bool)
	for _, id := range ids {
		if seen[id] {
			continue
		}
		seen[id] = true
		j, items := m.remove(id, deleteFile)
		report.add(items)
		if j != nil {
			waiting = append(waiting, j)
		}
	}
	for _, j := range waiting {
		select {
		case <-ctx.Done():
			return report, ctx.Err()
		case <-j.done:
			report.add(j.removal)
		}
	}
	m.mu.Lock()
	ready := !m.closed
	for _, id := range ids {
		if m.tasks[id] != nil {
			ready = false
			break
		}
	}
	m.mu.Unlock()
	if !ready {
		return report, errors.New("任务还没停止，请稍后重试")
	}
	if err := m.flush(); err != nil {
		return report, errors.New("未能保存任务列表，请检查剩余空间后重试")
	}
	return report, nil
}

// PauseAll 暂停所有任务。
func (m *Manager) PauseAll() {
	m.mu.Lock()
	defer m.mu.Unlock()
	for _, id := range m.order {
		m.pauseLocked(m.tasks[id])
	}
}

// ResumeAll 继续所有已暂停和失败的任务。
func (m *Manager) ResumeAll() {
	m.mu.Lock()
	defer m.mu.Unlock()
	for _, id := range m.order {
		m.resumeLocked(m.tasks[id])
	}
	m.scheduleLocked()
}

// ClearCompleted 从列表中移除已完成的任务（文件保留）。
func (m *Manager) ClearCompleted() {
	m.mu.Lock()
	defer m.mu.Unlock()
	keep := make([]string, 0, len(m.order))
	for _, id := range m.order {
		t := m.tasks[id]
		if t.Status != StatusCompleted {
			keep = append(keep, id)
			continue
		}
		m.finishInBackgroundLocked(t)
		delete(m.tasks, id)
		m.events.TaskRemoved(id)
	}
	if len(keep) != len(m.order) {
		m.order = keep
		m.saveLocked()
	}
}

// RetryFailed 重试所有失败的任务，返回重试的数量。
func (m *Manager) RetryFailed() int {
	m.mu.Lock()
	defer m.mu.Unlock()
	n := 0
	for _, id := range m.order {
		if t := m.tasks[id]; t.Status == StatusFailed && m.resumeLocked(t) {
			n++
		}
	}
	if n > 0 {
		m.scheduleLocked()
	}
	return n
}

// Settings 返回当前设置。
func (m *Manager) Settings() config.Settings {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.settings
}

// UpdateSettings 修改设置并保存。代理设置在重启后生效。
func (m *Manager) UpdateSettings(s config.Settings) (config.Settings, error) {
	m.settingsMu.Lock()
	defer m.settingsMu.Unlock()
	s.Normalize(m.defaults)
	if err := fsutil.WriteJSON(m.settingsPath(), s); err != nil {
		return m.Settings(), fmt.Errorf("保存设置失败：%w", err)
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	m.settings = s
	m.limitLocked()
	m.scheduleLocked() // 同时下载数调大后立即开始更多任务
	return s, nil
}

// limitLocked 按设置里的限速和现在各自的速度，重新分给引擎和自己下载数据的平台。每次统计速度时调用。
func (m *Manager) limitLocked() {
	total := m.settings.SpeedLimitKB * 1024
	var ownTasks, engTasks int
	var ownSpeed, engSpeed int64
	for _, j := range m.jobs {
		if j.own {
			ownTasks++
			ownSpeed += j.speed
		} else if j.dl != nil {
			engTasks++
			engSpeed += j.speed
		}
	}
	own, eng := splitLimit(total, ownTasks, engTasks, ownSpeed, engSpeed)
	// 差一点点不用改（每半秒算一次）；开关限速、回到全部归一边时要改准
	changed := func(old, now int64) bool {
		d := old - now
		return d != 0 && (old == 0 || now == 0 || now == total || d > total/50 || -d > total/50)
	}
	if changed(m.ownRate, own) {
		m.ownRate = own
		for _, l := range m.ownLimiters {
			l.SetSpeedLimit(own)
		}
	}
	if changed(m.limiter.Rate(), eng) {
		m.limiter.SetRate(eng)
	}
}

// ---------------- 内部实现 ----------------

func (m *Manager) settingsPath() string { return filepath.Join(m.dataDir, "settings.json") }
func (m *Manager) tasksPath() string    { return filepath.Join(m.dataDir, "tasks.json") }

func (m *Manager) scheduleLocked() {
	if !m.started || m.closed || len(m.jobs) >= m.settings.MaxConcurrent {
		return
	}
	// 定时器触发后，排队中和正在试连的任务仍没有拿到数据，不能把它们当作网络已恢复。
	waiting := 0
	for _, t := range m.tasks {
		if (t.Status == StatusQueued || t.Status == StatusRunning) && t.NetworkWaits > 0 && !m.networkOK.After(t.waitSince) {
			waiting++
			if waiting >= 2 {
				break
			}
		}
	}
	probing := false
	for id, j := range m.jobs {
		if m.tasks[id].NetworkWaits > 0 {
			probing = true
		}
		if j.offline {
			return
		}
	}
	for len(m.jobs) < m.settings.MaxConcurrent {
		var next *Task
		for _, id := range m.order {
			if t := m.tasks[id]; t.Status == StatusQueued && t.RetryAt == 0 && (!probing || t.NetworkWaits == 0) {
				if t.NetworkWaits == 0 && waiting >= 2 && !m.allowFresh {
					continue
				}
				next = t
				break
			}
		}
		if next == nil {
			return
		}
		m.startLocked(next)
		if next.NetworkWaits == 0 {
			m.allowFresh = false
		}
		if next.NetworkWaits > 0 {
			probing = true
		}
	}
}

func (m *Manager) startLocked(t *Task) {
	ctx, cancel := context.WithCancelCause(context.Background())
	j := &job{cancel: cancel, phase: "正在解析", done: make(chan struct{})}
	m.jobs[t.ID] = j
	t.Status = StatusRunning
	t.Error, t.NeedLogin, t.Code = "", false, ""
	t.RetryAt = 0
	m.saveLocked()
	m.events.TaskUpdated(m.viewLocked(t))
	m.wg.Add(1)
	go func() {
		defer m.wg.Done()
		defer close(j.done)
		err := engine.Guard("下载任务", func() error {
			// 先记下“正在运行”，否则首次解析立刻崩溃时一直只能读回“排队中”。
			// 普通任务沿用原来的存盘失败处理；上次已崩过的任务，无法留记录时先停。
			saveErr := m.flush()
			if saveErr != nil && t.Crashes > 0 {
				return engine.Permanent(saveErr)
			}
			for attempt := 1; ; attempt++ {
				err := m.download(ctx, t, j)
				if !engine.Offline(err) || ctx.Err() != nil {
					return err
				}
				m.mu.Lock()
				j.offline = true
				j.beforeOffline = j.received.Load()
				j.dl = nil
				j.phase = "网络没有反应，正在重新连接"
				j.speed = 0
				m.saveLocked()
				m.events.TaskUpdated(m.viewLocked(t))
				m.mu.Unlock()
				// 不拿新任务试网，也不访问额外的网站。沿用原任务的保存位置和分段进度。
				select {
				case <-ctx.Done():
					return ctx.Err()
				case <-time.After(min(retryDelay(attempt), time.Minute)):
				}
			}
		})
		m.finishJob(ctx, t, j, err)
	}()
}

func (m *Manager) download(ctx context.Context, t *Task, j *job) error {
	m.mu.Lock()
	res := m.resolvers[t.Provider]
	name := t.Name
	conns := t.Conns
	if conns <= 0 {
		conns = m.settings.ConnsPerTask
	}
	m.mu.Unlock()
	if res == nil {
		return engine.Permanent(fmt.Errorf("不支持的平台：%s", t.Provider))
	}
	if m.captchaHandler != nil {
		ctx = engine.WithCaptchaHandler(ctx, func(ctx context.Context, c engine.Captcha) (string, error) {
			c.Prompt = name + "：" + c.Prompt
			return m.captchaHandler(ctx, c)
		})
	}

	// 平台适配器可以汇报当前阶段（例如“正在转存到网盘”），界面会显示出来
	ctx = engine.WithPhaseReporter(ctx, func(text string) {
		m.mu.Lock()
		j.phase = text
		m.events.TaskUpdated(m.viewLocked(t))
		m.mu.Unlock()
	})
	// 临时转存信息属于恢复所必需的数据，不能等待普通进度的 250ms 合并写盘。
	// durable 仅在同步写成功后更新，避免 Provider 的早期回调和最终 Persist 重复刷盘。
	var persistMu sync.Mutex
	var durable json.RawMessage
	persist := func(raw json.RawMessage) error {
		persistMu.Lock()
		defer persistMu.Unlock()
		if !json.Valid(raw) {
			return engine.Permanent(errors.New("临时转存记录不是有效的 JSON"))
		}
		if bytes.Equal(durable, raw) {
			return nil
		}
		m.mu.Lock()
		t.Source = append(json.RawMessage(nil), raw...)
		m.saveLocked()
		m.mu.Unlock()
		if err := m.flush(); err != nil {
			return engine.Permanent(fmt.Errorf("无法保存临时转存记录：%w", err))
		}
		durable = append(json.RawMessage(nil), raw...)
		return nil
	}
	ctx = engine.WithSourcePersister(ctx, persist)
	// 每次解析均使用最新的平台信息；兼容只返回 Source.Persist 的旧适配器。
	resolve := func(ctx context.Context, refresh bool) (*engine.Source, error) {
		m.mu.Lock()
		cur := t.Source
		m.mu.Unlock()
		s, err := res.Resolve(ctx, cur, refresh)
		if s != nil && len(s.Persist) > 0 {
			if perr := persist(s.Persist); perr != nil {
				return nil, perr
			}
		}
		return s, err
	}

	src, err := resolve(ctx, false)
	if err != nil {
		return err
	}

	if err := m.preparePath(t, src); err != nil {
		return err
	}
	bt := t.Provider == share.Torrent && src.Fetch != nil
	if bt {
		if err := m.prepareTorrent(ctx, t, src.RelativeFiles, src.AllFiles); err != nil {
			return err
		}
		ids := make(map[string]string, len(t.Outputs))
		guard := &engine.OutputGuard{}
		for _, f := range t.Outputs {
			ids[f.Relative] = f.ID
			if t.Crashes == 0 {
				guard.Reserve(f.Relative, f.Size, f.Modified)
			}
		}
		guard.Accept = func(rel string, h *os.File) bool {
			st, err := h.Stat()
			return err == nil && ids[rel] != "" && fileID(h, st) == ids[rel] && guard.Unchanged(rel, st.Size(), st.ModTime().UnixNano())
		}
		ctx = engine.WithFetchGuard(ctx, guard)
	}
	m.mu.Lock()
	partial := t.FilePath + partialExt
	state := t.State
	if src.Size >= 0 {
		t.Size = src.Size
	}
	j.phase = phaseDownloading
	m.saveLocked()
	m.events.TaskUpdated(m.viewLocked(t))
	m.mu.Unlock()

	var runErr error
	if src.Fetch != nil {
		runErr = m.fetch(ctx, t, j, src, partial)
	} else {
		var first atomic.Pointer[engine.Source]
		first.Store(src)
		getSource := func(ctx context.Context, refresh bool) (*engine.Source, error) {
			if !refresh {
				if s := first.Swap(nil); s != nil {
					return s, nil
				}
			}
			return resolve(ctx, refresh)
		}
		if len(t.Outputs) != 1 {
			return singleChanged()
		}
		original := t.Outputs[0]
		j.writing.Store(false)
		dl := engine.New(engine.Options{
			Path: partial,
			AcceptFile: func(h *os.File) error {
				if err := original.acceptSingle(h); err != nil {
					return err
				}
				j.writing.Store(true)
				return nil
			},
			Conns:   conns,
			Client:  m.client,
			Limiter: m.limiter,
			Counter: &j.received,
		}, getSource, state)
		m.mu.Lock()
		j.dl = dl
		m.mu.Unlock()

		runErr = dl.Run(ctx)

		m.mu.Lock()
		j.dl = nil // 这轮已经交还文件，迟到的检查点不能覆盖最终进度和文件记录。
		if !j.writing.Load() {
			m.mu.Unlock()
			return runErr // 探测或验明文件失败。不能登记此时路径下的外来内容。
		}
		t.State = dl.State()
		if s := dl.Size(); s >= 0 {
			t.Size = s
		}
		t.Downloaded = dl.Downloaded()
		m.mu.Unlock()
		// 只更新实际写入的原件。即使出错，也不能把路径下的新文件登记为任务所有。
		now, ok := identify(partial, "", false)
		if !ok || now.ID != original.ID || runErr == nil && dl.Size() >= 0 && now.Size != dl.Size() {
			return singleChanged()
		}
		m.mu.Lock()
		t.Outputs = []OutputFile{now}
		m.mu.Unlock()
	}
	if bt {
		if err := m.recordTorrent(t, runErr == nil, engine.FetchGuard(ctx)); err != nil {
			return err
		}
	} else if src.Fetch != nil && t.Tracking {
		// 文件句柄已关闭。成功时下一步只改根路径的名字，文件身份不变。
		outputs := recordOutputs(partial, src.RelativeFiles, runErr != nil && src.Fetch != nil)
		m.mu.Lock()
		t.Outputs = outputs
		m.mu.Unlock()
	}
	if runErr != nil {
		return runErr
	}
	var verified string
	if src.Verify != nil {
		m.mu.Lock()
		j.phase = "正在校验"
		m.events.TaskUpdated(m.viewLocked(t))
		m.mu.Unlock()
		verified = src.VerifyName
		vctx := engine.WithVerifyReporter(ctx, func(name string) { verified = name })
		// 种子按所选文件逐项登记并核对分块。多文件时 partial 是目录，
		// 不能当成普通单文件核验或按损坏单件清理。
		if !bt {
			if err := checkSingle(partial, t.Outputs); err != nil {
				return err
			}
		}
		if err := src.Verify(vctx, partial); err != nil {
			if ctx.Err() != nil {
				return ctx.Err() // 校验时被暂停：下次继续时会重新校验
			}
			if bt {
				return err
			}
			return m.discardCorrupt(t, partial)
		}
	}
	if bt {
		if t.LegacyBT {
			removeLegacyNeighbors(partial, src.AllFiles, t.Outputs)
		}
		if err := checkTorrentTree(partial, t.Outputs); err != nil {
			return err
		}
	}
	if err := m.finalize(t); err != nil {
		return err
	}
	m.mu.Lock()
	t.Verified = verified
	m.mu.Unlock()
	return nil
}

// fetch 让平台自己下载（engine.Source.Fetch，BT 种子用）：进度由平台汇报，速度按已下好的字节数的增长算。
func (m *Manager) fetch(ctx context.Context, t *Task, j *job, src *engine.Source, partial string) error {
	m.mu.Lock()
	j.own = true
	m.mu.Unlock()
	var last int64
	report := func(p engine.FetchProgress) {
		m.mu.Lock()
		defer m.mu.Unlock()
		if p.Received > last {
			j.received.Add(p.Received - last)
			last = p.Received
		}
		t.Downloaded = p.Done
		if p.Size >= 0 {
			t.Size = p.Size
		}
		j.peers = p.Peers
	}
	return src.Fetch(ctx, partial, report)
}

func (m *Manager) addCleanupLocked(provider string, source json.RawMessage, err error) {
	c := Cleanup{Provider: provider, Source: source}
	if err != nil {
		c.Tries = 1
		c.LastErr = err.Error()
	}
	m.cleanups = append(m.cleanups, c)
	m.saveLocked()
}

// 完成和移除走同一条善后队列。先登记，成功落盘后才允许访问网盘。
func (m *Manager) finishInBackgroundLocked(t *Task) {
	_, ok := m.resolvers[t.Provider].(Finisher)
	if !ok || t.Cleaned {
		return
	}
	t.Cleaned = true
	// 先把清理意图加入持久化状态，再删除任务。首次清理中断也能在重启后重试。
	m.addCleanupLocked(t.Provider, t.Source, nil)
	m.startCleanupsLocked(cleanupNew)
}

// retryCleanupsLocked 定时重试待清理的善后工作。
func (m *Manager) retryCleanupsLocked() {
	m.startCleanupsLocked(cleanupPeriodic)
}

type cleanupTrigger int

const (
	cleanupNew cleanupTrigger = iota
	cleanupPeriodic
	cleanupOnStart
)

func (m *Manager) startCleanupsLocked(trigger cleanupTrigger) {
	if len(m.cleanups) == 0 || m.closed || m.cleanupRunning {
		return
	}
	now := time.Now().Unix()
	due := func(c Cleanup) bool {
		return c.Retained == 0 && (c.Tries == 0 || trigger == cleanupOnStart ||
			trigger == cleanupPeriodic && c.RetryAfter <= now)
	}
	if !slices.ContainsFunc(m.cleanups, due) {
		return
	}
	// 重试成功前保留记录，持久化与 Sweep 都仍能看到它。并发新增的记录会追加到尾部。
	pending := append([]Cleanup(nil), m.cleanups...)
	m.cleanupRunning = true
	m.bg.Add(1)
	go func() {
		defer m.bg.Done()
		if err := m.flush(); err != nil {
			m.mu.Lock()
			m.cleanupRunning = false
			m.mu.Unlock()
			return
		}
		var waiting, failed []Cleanup
		retained := make(map[string]int)
		// 首次清理不受旧记录限额影响。未轮到的排到下轮最前，避免长期失败的任务堵住后面的。
		retries := 20
		for i, c := range pending {
			if c.Retained > 0 {
				retained[c.Provider] += c.Retained
				continue
			}
			if !due(c) || (c.Tries > 0 && retries == 0) || m.bgCtx.Err() != nil {
				waiting = append(waiting, c)
				continue
			}
			m.mu.Lock()
			f, ok := m.resolvers[c.Provider].(Finisher)
			m.mu.Unlock()
			if !ok {
				failed = append(failed, c) // 平台还没注册：留着下次
				continue
			}
			if c.Tries > 0 {
				retries--
			}
			ctx, cancel := context.WithTimeout(m.bgCtx, time.Minute)
			// 预先批量转存的回执可能到清理时才交给队列。访问网盘前先持久化，
			// 失败重试也要沿用更新后的记录。此批结束前队列只会向尾部追加。
			ctx = engine.WithSourcePersister(ctx, func(raw json.RawMessage) error {
				c.Source = append(json.RawMessage(nil), raw...)
				m.mu.Lock()
				m.cleanups[i].Source = c.Source
				m.saveLocked()
				m.mu.Unlock()
				return m.flush()
			})
			err := engine.Guard("清理临时文件", func() error { return f.Finish(ctx, c.Source) })
			cancel()
			if errors.Is(err, staging.ErrRetained) {
				retained[c.Provider]++
				continue
			}
			if err != nil && m.bgCtx.Err() != nil { // 软件要退出了，没做完：不算一次失败，下次启动再来
				failed = append(failed, c)
				continue
			}
			if err != nil {
				m.noteExpired(c.Provider, err)
				if c.Tries < 50 {
					c.Tries++
				}
				c.LastErr = err.Error()
				if c.Tries >= 50 {
					c.RetryAfter = time.Now().Add(6 * time.Hour).Unix()
				}
				failed = append(failed, c)
			}
		}
		// 不确定归属的副本不再尝试删除，也不保留原始链接、提取码或账号标记。
		for provider, count := range retained {
			failed = append(failed, Cleanup{Provider: provider, Source: json.RawMessage("{}"), Retained: count, LastErr: staging.ErrRetained.Error()})
		}
		m.mu.Lock()
		added := len(m.cleanups) > len(pending) && m.cleanups[len(pending)].Tries == 0
		m.cleanups = append(append(waiting, failed...), m.cleanups[len(pending):]...)
		m.cleanupRunning = false
		m.saveLocked()
		if added {
			m.startCleanupsLocked(cleanupNew)
		}
		m.mu.Unlock()
	}()
}

// sweepLocked 提供本机引用作为保护名单。未列入的文件也可能属于用户或另一台设备。
func (m *Manager) sweepLocked() {
	refs := map[string][]json.RawMessage{}
	for _, t := range m.tasks {
		refs[t.Provider] = append(refs[t.Provider], t.Source)
	}
	for _, c := range m.cleanups {
		refs[c.Provider] = append(refs[c.Provider], c.Source)
	}
	for name, r := range m.resolvers {
		s, ok := r.(Sweeper)
		if !ok {
			continue
		}
		list := refs[name]
		m.bg.Add(1)
		go func() {
			defer m.bg.Done()
			ctx, cancel := context.WithTimeout(m.bgCtx, 2*time.Minute)
			defer cancel()
			if err := engine.Guard("清理残留", func() error { return s.Sweep(ctx, list) }); err != nil && m.bgCtx.Err() == nil {
				log.Printf("清理残留临时文件失败（%s）：%v", name, err)
				m.noteExpired(name, err)
			}
		}()
	}
}

// noteExpired 在网盘说登录已失效时告诉外壳。放在单独的 goroutine 里：外壳可能要再问一次网盘。
func (m *Manager) noteExpired(provider string, err error) {
	if m.onExpired != nil && errors.Is(err, account.ErrExpired) {
		go m.onExpired(provider)
	}
}

// PendingCleanups 返回还没完成的善后工作数量（给界面提示用）。
func (m *Manager) PendingCleanups() int {
	return m.CleanupCounts().Pending
}

// CleanupCounts 将仍会重试的记录与仅提示、不会再尝试删除的累计记录分开。
func (m *Manager) CleanupCounts() CleanupCounts {
	m.mu.Lock()
	defer m.mu.Unlock()
	var counts CleanupCounts
	for _, c := range m.cleanups {
		if c.Retained > 0 {
			counts.Retained += c.Retained
		} else {
			counts.Pending++
		}
	}
	return counts
}

// 同一任务只有一个下载协程修改路径。锁住路径分配，不妨碍查询任务和接收暂停请求。
func (m *Manager) preparePath(t *Task, src *engine.Source) error {
	m.filesMu.Lock()
	defer m.filesMu.Unlock()
	if src.Fetch == nil && t.Provider != share.Torrent {
		m.checkSingleResume(t, src.Verify != nil)
	}
	if t.FilePath == "" { // 第一次开始：确定最终文件名
		name := t.Name
		if !t.NameFixed && src.FileName != "" {
			name = src.FileName
		}
		name = fsutil.SanitizeName(name)
		parents := m.newParents(t)
		if err := os.MkdirAll(t.SaveDir, 0o755); err != nil {
			return engine.Permanent(fmt.Errorf("无法创建下载目录：%w", err))
		}
		// 临时文件（正式文件名 + .pandl）也不能撞上：新任务会截断打开它，目录里遗留的同名 .pandl 会被覆盖
		taken := m.pathTaken(t.ID)
		p, err := fsutil.UniquePath(t.SaveDir, name, func(p string) bool {
			if taken(p) || taken(p+partialExt) {
				return true
			}
			if t.Provider == share.Torrent && len(src.RelativeFiles) == 0 {
				part := p + partialExt + ".part"
				if _, err := os.Lstat(part); !os.IsNotExist(err) || taken(part) {
					return true
				}
			}
			_, err := os.Lstat(p + partialExt)
			return err == nil
		})
		if err != nil {
			return engine.Permanent(err)
		}
		recorded := recordParents(t.Root, parents)
		m.mu.Lock()
		t.FilePath = p
		t.Tracking = true
		t.Parents = recorded
		t.Name = filepath.Base(t.FilePath)
		m.mu.Unlock()
	}
	partial := t.workingPath()
	// 暂停期间同名文件可能已被换掉。打开写入前核对，不让失败后的收尾重新登记替换件。
	for _, before := range t.Outputs {
		now, ok := identify(partial, before.Relative, false)
		// BT 异常退出时，任务记录仍是启动时的大小。仅同一个文件允许重新核对分块。
		recheck := t.Provider == share.Torrent && t.Crashes > 0 && now.ID == before.ID
		if !ok || now != before && !recheck {
			return engine.Permanent(errors.New("下载临时文件已变动，已停止下载，请检查保存目录"))
		}
	}
	if src.Fetch == nil && t.Provider != share.Torrent {
		return m.prepareSingle(t)
	}
	return nil
}

// finalize 把临时文件改名为正式文件名。
func (m *Manager) finalize(t *Task) error {
	m.filesMu.Lock()
	defer m.filesMu.Unlock()
	final := t.FilePath
	partial := final + partialExt
	if _, err := os.Stat(final); err == nil { // 期间有同名文件出现了：换个名字
		p, err := fsutil.UniquePath(filepath.Dir(final), filepath.Base(final), m.pathTaken(t.ID))
		if err != nil {
			return engine.Permanent(fmt.Errorf("下载完成但找不到可用的文件名：%w", err))
		}
		final = p
	}

	if t.Provider == share.Torrent {
		for _, f := range t.Outputs {
			if now, ok := identify(partial, f.Relative, false); !ok || now != f {
				return torrentChanged()
			}
		}
	} else if len(t.Outputs) == 1 && t.Outputs[0].Relative == "" {
		if err := checkSingle(partial, t.Outputs); err != nil {
			return err
		}
	}
	if err := fsutil.RenameNew(partial, final); err != nil {
		return engine.Permanent(fmt.Errorf("下载完成但重命名文件失败：%w", err))
	}
	m.mu.Lock()
	t.FilePath = final
	t.Name = filepath.Base(final)
	m.mu.Unlock()
	return nil
}

func (m *Manager) finishJob(ctx context.Context, t *Task, j *job, err error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	delete(m.jobs, t.ID)
	t.Crashes = 0
	cause := context.Cause(ctx)
	var rc removeCause
	switch {
	case errors.As(cause, &rc):
		j.removal = m.removeLocked(t, err == nil, rc.deleteFile)
		m.scheduleLocked()
		return
	case err == nil:
		t.Status = StatusCompleted
		m.networkOK = time.Now()
		t.NetworkWaits = 0
		t.FinishedAt = time.Now().UnixMilli()
		t.Error, t.NeedLogin, t.Code = "", false, ""
		t.AutoRetries = 0
		t.Downloaded = t.Size
		t.State = engine.State{Size: t.Size, Started: true}
		m.finishInBackgroundLocked(t)
	case errors.Is(cause, errPause):
		t.Status = StatusPaused
	case errors.Is(cause, errShutdown):
		t.Status = StatusQueued // 下次启动继续
	case engine.NetworkTimeout(err) && !account.NeedsLogin(err) && !m.closed &&
		(t.waitSince.IsZero() || !m.networkOK.After(t.waitSince)):
		// 尚无证据表明只是一个坏节点。让出下载名额，原任务自己限频重连。
		t.Status = StatusQueued
		if t.waitSince.IsZero() {
			t.waitSince = time.Now()
		}
		t.NetworkWaits = min(max(t.NetworkWaits, 0)+1, 5)
		m.retryLaterLocked(t, min(retryDelay(t.NetworkWaits), 5*time.Minute))
	default:
		t.NetworkWaits = 0
		t.Status = StatusFailed
		shown := engine.Friendly(err)
		if shown != err {
			log.Printf("下载出错（%s）：%v", t.Provider, err) // 界面上显示的是看得懂的话，原文记在日志里
		}
		t.Error, t.NeedLogin, t.Code = shown.Error(), account.NeedsLogin(err), problem.Code(shown)
		m.noteExpired(t.Provider, err)
		if !engine.IsPermanent(err) && t.AutoRetries < m.settings.MaxAutoRetries && !m.closed {
			t.AutoRetries++
			m.retryLaterLocked(t, retryDelay(t.AutoRetries))
		}
	}
	m.saveLocked()
	m.events.TaskUpdated(m.viewLocked(t))
	m.scheduleLocked()
}

// retryDelay：第 1 次 5 秒，之后每次乘 3，最多 10 分钟。
func retryDelay(n int) time.Duration {
	d := 5 * time.Second
	for i := 1; i < n && d < 10*time.Minute; i++ {
		d *= 3
	}
	if d > 10*time.Minute {
		d = 10 * time.Minute
	}
	return d
}

func (m *Manager) retryLaterLocked(t *Task, delay time.Duration) {
	t.RetryAt = time.Now().Add(delay).UnixMilli()
	id := t.ID
	var timer *time.Timer
	timer = m.afterFunc(delay, func() {
		m.mu.Lock()
		defer m.mu.Unlock()
		if m.timers[id] == timer {
			m.autoRetryLocked(id)
		}
	})
	m.timers[id] = timer
}

func (m *Manager) autoRetryLocked(id string) {
	delete(m.timers, id)
	t := m.tasks[id]
	if m.closed || t == nil || (t.Status != StatusFailed && t.Status != StatusQueued) || t.RetryAt == 0 {
		return
	}
	t.Status = StatusQueued
	t.RetryAt = 0
	if t.NetworkWaits > 0 {
		m.allowFresh = true
	}
	m.saveLocked()
	m.events.TaskUpdated(m.viewLocked(t))
	m.scheduleLocked()
}

func (m *Manager) stopTimerLocked(id string) {
	if tm := m.timers[id]; tm != nil {
		tm.Stop()
		delete(m.timers, id)
	}
}

// removeLocked 从列表删除任务，并删除临时文件；completed && deleteFile 时连正式文件也删除。
func (m *Manager) removeLocked(t *Task, completed, deleteFile bool) []RemovalItem {
	m.finishInBackgroundLocked(t) // 例如删除临时转存到网盘里的文件
	delete(m.tasks, t.ID)
	for i, id := range m.order {
		if id == t.ID {
			m.order = append(m.order[:i], m.order[i+1:]...)
			break
		}
	}
	m.saveLocked()
	m.events.TaskRemoved(t.ID)
	// 此时任务已从队列摘下，不再有下载者。保留原先的同步返回约定。
	m.mu.Unlock()
	defer m.mu.Lock()
	m.filesMu.Lock()
	defer m.filesMu.Unlock()
	return m.removeLocal(t, completed, deleteFile)
}

// pathTaken 判断某个路径是否已被其他任务占用。
func (m *Manager) pathTaken(self string) func(string) bool {
	return func(p string) bool {
		m.mu.Lock()
		defer m.mu.Unlock()
		for id, t := range m.tasks {
			if id == self || t.FilePath == "" {
				continue
			}
			if strings.EqualFold(t.FilePath, p) || t.Status != StatusCompleted &&
				(strings.EqualFold(t.FilePath+partialExt, p) ||
					t.Provider == share.Torrent && strings.EqualFold(t.FilePath+partialExt+".part", p)) {
				return true
			}
		}
		return false
	}
}

func (m *Manager) viewLocked(t *Task) TaskView {
	v := TaskView{
		BatchID:    t.BatchID,
		BatchSize:  t.BatchSize,
		Notice:     t.Notice,
		ID:         t.ID,
		Provider:   t.Provider,
		Name:       t.Name,
		SaveDir:    t.SaveDir,
		FilePath:   t.FilePath,
		Size:       t.Size,
		Downloaded: t.Downloaded,
		Status:     t.Status,
		Error:      t.Error,
		Code:       t.Code,
		NeedLogin:  t.NeedLogin,
		ETA:        -1,
		CreatedAt:  t.CreatedAt,
		FinishedAt: t.FinishedAt,
		RetryAt:    t.RetryAt,
		Verified:   t.Verified,
		Files:      t.Files,
	}
	if t.Status == StatusQueued && t.NetworkWaits > 0 && t.RetryAt != 0 {
		// 沿用两端已支持的可暂停等待状态，不向 UI 报失败，也不占实际连接。
		v.Status = StatusRunning
		v.Phase = "网络没有反应，正在重新连接"
	}
	if t.Status == StatusCompleted {
		v.Outputs = t.Outputs
	}
	if j := m.jobs[t.ID]; j != nil {
		v.Phase = m.phaseLocked(t, j)
		v.Speed = j.speed
		if j.dl != nil {
			v.Downloaded = j.dl.Downloaded()
			v.Conns = j.dl.ActiveConns()
		} else if j.peers > 0 {
			v.Conns = j.peers
		}
		if v.Speed > 0 && v.Size > 0 {
			v.ETA = (v.Size - v.Downloaded) / v.Speed
		}
	}
	return v
}

const phaseDownloading = "正在下载"

// abroad 是国内不开代理就很慢、甚至连不上的网盘。
var abroad = map[string]string{"mega": "Mega", "pikpak": "PikPak"}

// phaseLocked 返回给界面看的阶段。国外的网盘在国内直连，常常连得上、但每秒只有几 KB，
// 光写「正在下载」用户会以为软件坏了，所以慢成这样时说明原因。
func (m *Manager) phaseLocked(t *Task, j *job) string {
	site := abroad[t.Provider]
	if site == "" || !j.slow.slow || j.phase != phaseDownloading || (m.settings.SpeedLimitKB > 0 && m.settings.SpeedLimitKB < 100) {
		return j.phase
	}
	return phaseDownloading + "，但很慢：国内下 " + site + " 要开代理（VPN），开了的话换个节点"
}

func (m *Manager) tickLoop() {
	defer close(m.tickDone)
	tk := time.NewTicker(500 * time.Millisecond)
	defer tk.Stop()
	n := 0
	for {
		select {
		case <-m.stopTick:
			return
		case <-tk.C:
			n++
			m.tick(n%10 == 0) // 每 5 秒保存一次进度
			if n%1200 == 0 {  // 每 10 分钟重试一次失败的善后
				m.mu.Lock()
				m.retryCleanupsLocked()
				m.mu.Unlock()
			}
		}
	}
}

func (m *Manager) tick(checkpoint bool) {
	now := time.Now()
	type cp struct {
		t       *Task
		j       *job
		dl      *engine.Download
		partial string
		output  OutputFile
	}
	var cps []cp
	var p Progress

	m.mu.Lock()
	for _, id := range m.order {
		j := m.jobs[id]
		if j == nil {
			continue
		}
		t := m.tasks[id]
		if j.received.Load() > j.meter.lastBytes {
			m.networkOK = now
			if t.NetworkWaits > 0 {
				t.NetworkWaits = 0
				t.waitSince = time.Time{}
				m.scheduleLocked()
			}
		}
		if j.offline && j.received.Load() > j.beforeOffline {
			j.offline = false
			m.scheduleLocked()
		}
		j.speed = j.meter.sample(j.received.Load(), now)
		j.slow.sample(j.received.Load(), now, j.phase == phaseDownloading)
		item := ProgressItem{ID: id, Phase: m.phaseLocked(t, j), Speed: j.speed, ETA: -1}
		if j.dl != nil {
			t.Downloaded = j.dl.Downloaded()
			if s := j.dl.Size(); s >= 0 {
				t.Size = s
			}
			item.Conns = j.dl.ActiveConns()
			if checkpoint && j.writing.Load() {
				c := cp{t: t, j: j, dl: j.dl}
				if len(t.Outputs) == 1 && t.Outputs[0].Relative == "" {
					c.partial = t.FilePath + partialExt
				}
				cps = append(cps, c)
			}
		} else if j.peers > 0 {
			item.Conns = j.peers
		}
		item.Downloaded, item.Size = t.Downloaded, t.Size
		if j.speed > 0 && t.Size > 0 {
			item.ETA = (t.Size - t.Downloaded) / j.speed
		}
		p.Items = append(p.Items, item)
		p.TotalSpeed += j.speed
	}
	m.limitLocked()
	p.Running = len(m.jobs)
	// 在锁里发出，保证不会排在“任务已完成”之类的事件后面
	if len(p.Items) > 0 || m.lastRunning > 0 {
		m.events.Progress(p)
	}
	m.lastRunning = len(p.Items)
	m.mu.Unlock()

	if len(cps) > 0 {
		// 刷盘可能较慢，不在锁里做
		states := make([]engine.State, len(cps))
		for i, c := range cps {
			states[i] = c.dl.Checkpoint()
			if c.partial != "" {
				cps[i].output, _ = identify(c.partial, "", false)
			}
		}
		m.mu.Lock()
		for i, c := range cps {
			if m.jobs[c.t.ID] == c.j && c.j.dl == c.dl {
				c.t.State = states[i]
				// 断网重连后同一个临时文件又有写入，进度与修改时间一起保存。
				// 未识别或换过的文件不能重新认领，恢复时仍须逐项核对。
				if c.output.ID != "" && c.output.ID == c.t.Outputs[0].ID {
					c.t.Outputs[0] = c.output
				}
			}
		}
		m.saveLocked()
		m.mu.Unlock()
	}
}

func (m *Manager) marshalLocked() []byte {
	list := make([]*Task, 0, len(m.order))
	for _, id := range m.order {
		list = append(list, m.tasks[id])
	}
	data, err := json.Marshal(struct {
		Tasks    []*Task   `json:"tasks"`
		Cleanups []Cleanup `json:"cleanups,omitempty"`
	}{list, m.cleanups})
	if err != nil {
		log.Printf("序列化任务列表失败：%v", err)
		return nil
	}
	return data
}

// saveInterval 是两次写盘之间的最短间隔：期间的多次修改合并成一次写盘（任务很多时很重要）。
const saveInterval = 250 * time.Millisecond

// 写锁在取快照之前拿，等待它和实际写盘时都不占队列锁。失败保留脏标记。
func (m *Manager) flush() error {
	var err error
	for attempt := 1; attempt <= 3; attempt++ {
		if err = m.writeLatest(); err == nil {
			return nil
		}
		log.Printf("保存任务列表失败（%d/3）：%v", attempt, err)
		if attempt < 3 {
			time.Sleep(saveInterval)
		}
	}
	return err
}

func (m *Manager) writeLatest() error {
	m.saveMu.Lock()
	defer m.saveMu.Unlock()
	m.mu.Lock()
	if m.saveClosed || !m.dirty {
		m.mu.Unlock()
		return nil
	}
	seq, data := m.generation, m.marshalLocked()
	m.mu.Unlock()
	if data == nil {
		return errors.New("无法序列化任务列表")
	}
	if err := fsutil.WriteFileAtomic(m.tasksPath(), data); err != nil {
		return err
	}
	m.mu.Lock()
	if m.generation == seq {
		m.dirty = false
	}
	m.mu.Unlock()
	return nil
}

// saveLocked 标记任务列表需要存盘，由后台协程合并后写盘（不阻塞）。
func (m *Manager) saveLocked() {
	if m.saveClosed || !m.started {
		return
	}
	m.generation++
	m.dirty = true
	select {
	case m.saveCh <- struct{}{}:
	default:
	}
}

func (m *Manager) saver() {
	defer close(m.saverDone)
	for range m.saveCh {
		m.mu.Lock()
		dirty := m.dirty && !m.saveClosed
		m.mu.Unlock()
		if dirty {
			_ = m.flush()
			time.Sleep(saveInterval)
		}
	}
}

func newID() string {
	var b [4]byte
	_, _ = rand.Read(b[:])
	return strconv.FormatInt(time.Now().UnixMilli(), 36) + hex.EncodeToString(b[:])
}

type nopSink struct{}

func (nopSink) TaskUpdated(TaskView) {}
func (nopSink) TaskRemoved(string)   {}
func (nopSink) Progress(Progress)    {}
