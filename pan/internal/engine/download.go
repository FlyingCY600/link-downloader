package engine

import (
	"context"
	"crypto/cipher"
	"errors"
	"fmt"
	"io"
	"math"
	"math/rand/v2"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"sync"
	"sync/atomic"
	"time"
)

// Options 是单个下载的参数。
type Options struct {
	Path         string        // 写入的文件路径（一般是 “文件名.pandl” 临时文件）
	Conns        int           // 最大并发连接数
	MinSplit     int64         // 动态拆分时每段的最小大小，默认 1MB
	BufSize      int           // 每条连接的缓冲区大小，默认 1MB
	Client       *http.Client  // 必填
	Limiter      *RateLimiter  // 全局限速，可为 nil
	Counter      *atomic.Int64 // 收到的字节数（测速用），可为 nil
	MaxRetries   int           // 单条连接连续失败多少次后放弃，默认 8
	StallTimeout time.Duration // 多久收不到数据算卡死，默认 30 秒（正在下着突然没动静的等得更短，见 stallAfter）

	// 队列已独占创建文件时，在截断或续写前核对实际打开的句柄。
	AcceptFile func(*os.File) error
}

const unknownEnd = math.MaxInt64

// Download 是一个文件的下载过程。
//
// 工作方式：把文件分成若干段，每条连接负责一段；某条连接下完自己那段后，
// 会把“剩余最多的那一段”从中间劈开，接手后半段（类似 IDM 的动态分段），
// 这样不会出现最后只剩一条慢连接拖尾的情况。
type Download struct {
	opts      Options
	getSource SourceFunc

	mu      sync.Mutex // 保护下面这些字段
	src     *Source
	srcGen  int // 每刷新一次地址加 1
	size    int64
	ranges  bool
	started bool
	segs    []*segment

	refreshMu         sync.Mutex
	refreshCount      int
	refreshDownloaded int64

	fileMu   sync.Mutex
	file     *os.File
	flushErr error // 第一次刷盘错误不能被后续一次成功掩盖
	stopIO   context.CancelFunc

	downloaded atomic.Int64 // 已写入磁盘的字节数
	active     atomic.Int32 // 正在传输的连接数

	runStart           time.Time // 本次 Run 开始时间（判断慢连接用）
	runStartDownloaded int64

	stallWait atomic.Int64 // 正在下着突然没动静时等多久（Duration）：重连有用就越来越短，见 stallAfter

	slowCutAt atomic.Int64 // 上次因为「先快后慢」断开重连的时间（UnixNano）：整个下载两次重连至少隔 slowCutGap
	renewAt   atomic.Int64 // 上次因为重连没用而换下载地址的时间（UnixNano）
}

// 「先快后慢」检测（Source.ReconnectSlow）。测试里会改小。
var (
	slowWindow     = time.Second      // 每隔多久算一次这条连接的速度
	slowMinPeak    = float64(1 << 20) // 峰值到过 1 MB/s 才算「先快」
	slowMaxRate    = float64(1 << 20) // 掉到 1 MB/s 以下、
	slowRatio      = 0.25             // 而且不到峰值的 1/4，
	slowSpan       = 2                // 连续 2 次（约 2 秒）才算被限速
	slowCutGap     = time.Second      // 整个下载两次断开重连至少隔这么久
	slowRenewAfter = 3 * time.Second  // 重连后这么久还没快起来：换下载地址
	slowRenewGap   = time.Minute      // 换下载地址至少隔这么久
)

// slowWatch 看一条连接是不是「先快后慢」。afterCut：这条连接是刚因为限速断开后重连的
type slowWatch struct {
	d        *Download
	start    time.Time
	winStart time.Time
	winBytes int64
	peak     float64
	slow     int
	afterCut bool
}

func (d *Download) newSlowWatch(src *Source, afterCut bool) *slowWatch {
	if !src.ReconnectSlow || (d.opts.Limiter != nil && d.opts.Limiter.Rate() > 0) {
		return nil // 用户自己限了速：慢是正常的
	}
	now := time.Now()
	return &slowWatch{d: d, start: now, winStart: now, afterCut: afterCut}
}

// add 记下收到的 n 字节，返回要不要断开（errSlowCut / errSlowRenew），不用断开时返回 nil
func (w *slowWatch) add(n int) error {
	now := time.Now()
	w.winBytes += int64(n)
	el := now.Sub(w.winStart)
	if el < slowWindow {
		return nil
	}
	rate := float64(w.winBytes) / el.Seconds()
	w.winBytes, w.winStart = 0, now
	if rate > w.peak {
		w.peak = rate
	}
	if w.peak >= slowMinPeak && rate < slowMaxRate && rate < w.peak*slowRatio {
		w.slow++
	} else {
		w.slow = 0
	}
	if w.slow >= slowSpan {
		last := w.d.slowCutAt.Load()
		if now.UnixNano()-last >= int64(slowCutGap) && w.d.slowCutAt.CompareAndSwap(last, now.UnixNano()) {
			return errSlowCut
		}
		return nil
	}
	// 刚重连过，过了一会儿还是没快起来：可能是按下载地址限速的，换个地址（隔一阵才换一次）
	if w.afterCut && w.peak < slowMinPeak && now.Sub(w.start) >= slowRenewAfter {
		w.afterCut = false
		last := w.d.renewAt.Load()
		if now.UnixNano()-last >= int64(slowRenewGap) && w.d.renewAt.CompareAndSwap(last, now.UnixNano()) {
			return errSlowRenew
		}
	}
	return nil
}

// 跨国线路、手机网络上常见：每条连接放一点数据就再也不动了，重新连又能放一点。死等 StallTimeout 的话大部分时间都在干等。
// 测试里会改小。
var (
	stallFirst = 15 * time.Second // 正在下着突然没动静：第一次等这么久就重连
	stallMin   = 4 * time.Second  // 重连以后又有数据了，说明重连有用：下次等一半，最短这么久
)

// stallAfter 返回一条已经收到过数据的连接，多久没动静算卡死。
// 一整块一整块交数据的来源（Open，如 Telegram）自己排队、自己管超时，两块之间隔多久都正常，这里只兜底。
func (d *Download) stallAfter(src *Source) time.Duration {
	if src.Open != nil {
		return 10 * d.opts.StallTimeout
	}
	if w := time.Duration(d.stallWait.Load()); w > 0 {
		return w
	}
	return min(stallFirst, d.opts.StallTimeout)
}

// stalled 在一条连接卡死以后调整下次等多久。got：这条连接卡住之前收到过数据。
func (d *Download) stalled(src *Source, got bool) {
	if src.Open != nil {
		return
	}
	w := d.stallAfter(src)
	if got {
		w = max(min(stallMin, d.opts.StallTimeout), w/2)
	} else {
		w = min(d.opts.StallTimeout, w*2) // 连上了但一点数据都没有：不是线路掐断，别急着重连
	}
	d.stallWait.Store(int64(w))
}

// 收尾接管：一条连接下载超过 stealMinAge 后，如果明显比平均慢（或一段时间没数据），
// 空闲连接会把它剩下的部分整个接过来。测试里会改小。
var (
	stealMinAge = 3 * time.Second
	stealIdle   = 2 * time.Second
	idleWait    = 250 * time.Millisecond
	flushEvery  = time.Second // 收得慢时，缓冲区没满也至少隔这么久写一次盘：进度走得平稳，软件突然被关掉也少丢一点
)

const (
	stealMinBytes = 64 * 1024 // 只是慢、没有停的连接，剩得比这还少就不接管了
	maxPatience   = 4
)

type segment struct {
	start, end, done int64
	// writing 是已经收到的数据的结束位置（在那条连接的缓冲区里或正在写盘，还没算进 done）。
	// 拆分、接管时必须从这里之后劈：前面的已经有了。以前接管时不算缓冲区里的，等于把它们扔了重下，
	// 线路差（每条连接放一点数据就不动）的时候几条连接轮流接管、轮流扔，卡在 99% 永远下不完。
	writing int64
	busy    bool
	// patience 是这一段连着几次「换了连接也没用」（新连接一点数据没收到，或者还是慢）：每多一次，
	// 下次判断「太慢」前多等一倍时间，免得没完没了地换。收到过数据、后来不动了的不算：换连接是有用的
	patience int
	// wake 叫醒负责这一段的连接：剩下的已经交给别的连接，不用再等数据了（不然要等到它自己超时，下载才算完成）
	wake func()

	fetchStart time.Time    // 当前这条连接开始下载这一段的时间
	recv       atomic.Int64 // 当前连接收到的字节数
	lastRecv   atomic.Int64 // 当前连接最后一次收到数据的时间（UnixNano）
}

func (s *segment) remaining() int64 { return s.end - s.start - s.done }

// splittable 返回这一段还能分给别的连接的字节数。
func (s *segment) splittable() int64 {
	cur := s.start + s.done
	if s.writing > cur {
		cur = s.writing
	}
	return s.end - cur
}

// New 创建下载。st 是上次保存的进度（全新下载传零值即可）。
func New(opts Options, getSource SourceFunc, st State) *Download {
	if opts.Conns <= 0 {
		opts.Conns = 1
	}
	if opts.MinSplit <= 0 {
		opts.MinSplit = 1 << 20
	}
	if opts.BufSize <= 0 {
		opts.BufSize = 1 << 20
	}
	if opts.MaxRetries <= 0 {
		opts.MaxRetries = 8
	}
	if opts.StallTimeout <= 0 {
		opts.StallTimeout = 30 * time.Second
	}
	d := &Download{opts: opts, getSource: getSource, size: st.Size, started: st.Started}
	if !st.Started {
		d.size = -1
	}
	for _, s := range st.Segments {
		d.segs = append(d.segs, &segment{start: s.Start, end: s.End, done: s.Done})
	}
	d.downloaded.Store(d.countDownloaded())
	return d
}

// Run 执行下载，直到完成、出错或 ctx 被取消（暂停）。
// 无论结果如何，之后都可以用 State() 拿到进度用于续传。
func (d *Download) Run(ctx context.Context) (runErr error) {
	if err := ctx.Err(); err != nil {
		return err
	}
	src, err := d.getSource(ctx, false)
	if err != nil {
		return err
	}
	size, ranges := src.Size, !src.NoRange
	if size < 0 && src.Open != nil {
		return Permanent(errors.New("不知道文件大小，没法下载"))
	}
	if size < 0 {
		info, err := Probe(ctx, d.opts.Client, src.URL, src.Header)
		if err != nil {
			return err
		}
		size, ranges = info.Size, info.Ranges && ranges
	}
	d.mu.Lock()
	d.src = src
	d.srcGen++
	d.mu.Unlock()

	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	if err := d.prepare(size, ranges, cancel); err != nil {
		return err
	}
	defer func() {
		if err := d.closeFile(); err != nil {
			// 即使临时文件仍是预分配的长度，也无法确认哪些分段真正落盘。
			d.mu.Lock()
			d.started, d.segs = false, nil
			d.downloaded.Store(0)
			d.mu.Unlock()
			var disk *DiskWriteError
			if !errors.As(runErr, &disk) {
				runErr = WriteError(err)
			}
		}
	}()
	d.mu.Lock()
	d.runStart = time.Now()
	d.runStartDownloaded = d.downloaded.Load()
	d.mu.Unlock()

	for {
		err := d.runWorkers(ctx)
		if errors.Is(err, ErrNoRange) && d.isRanged() {
			d.resetToSingle() // 服务器其实不支持分段：改成单连接从头下载
			continue
		}
		if err != nil {
			return err
		}
		break
	}
	if !d.isComplete() {
		return errors.New("下载意外中断（分段未全部完成）")
	}
	return nil
}

// State 返回当前进度（可保存到磁盘用于续传）。
func (d *Download) State() State {
	d.mu.Lock()
	defer d.mu.Unlock()
	st := State{Size: d.size, Started: d.started}
	for _, s := range d.segs {
		if s.remaining() > 0 {
			st.Segments = append(st.Segments, Segment{Start: s.start, End: s.end, Done: s.done})
		}
	}
	sort.Slice(st.Segments, func(i, j int) bool { return st.Segments[i].Start < st.Segments[j].Start })
	return st
}

// Checkpoint 先把已写的数据刷到磁盘，再返回进度。
// 这样保存下来的进度一定不超过磁盘上真实存在的数据，断电后续传也不会出错。
func (d *Download) Checkpoint() State {
	st := d.State()
	d.fileMu.Lock()
	defer d.fileMu.Unlock()
	if d.file != nil && d.flushErr == nil {
		if d.flushErr = d.file.Sync(); d.flushErr != nil {
			d.stopIO()
		}
	}
	if d.flushErr != nil {
		return State{Size: st.Size}
	}
	return st
}

// Downloaded 返回已写入磁盘的字节数。
func (d *Download) Downloaded() int64 { return d.downloaded.Load() }

// Size 返回文件大小，未知时小于 0。
func (d *Download) Size() int64 {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.size
}

// ActiveConns 返回正在传输数据的连接数。
func (d *Download) ActiveConns() int { return int(d.active.Load()) }

func (d *Download) isRanged() bool {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.ranges
}

func (d *Download) isComplete() bool {
	d.mu.Lock()
	defer d.mu.Unlock()
	for _, s := range d.segs {
		if s.remaining() > 0 {
			return false
		}
	}
	return true
}

func (d *Download) countDownloaded() int64 {
	if d.size < 0 {
		var n int64
		for _, s := range d.segs {
			n += s.done
		}
		return n
	}
	n := d.size
	for _, s := range d.segs {
		n -= s.remaining()
	}
	return n
}

// prepare 打开（或新建）临时文件，并决定是续传还是从头开始。
func (d *Download) prepare(size int64, ranges bool, stopIO context.CancelFunc) error {
	d.mu.Lock()
	defer d.mu.Unlock()

	resumable := d.started && size > 0 && d.size == size && ranges && fileSizeIs(d.opts.Path, size)
	if !resumable {
		d.started = false
		d.segs = nil
	}
	d.size = size
	d.ranges = ranges && size > 0

	if err := os.MkdirAll(filepath.Dir(d.opts.Path), 0o755); err != nil {
		return Permanent(fmt.Errorf("无法创建目录：%w", err))
	}
	flag := os.O_RDWR
	if d.opts.AcceptFile == nil {
		flag |= os.O_CREATE
		if !resumable {
			flag |= os.O_TRUNC
		}
	}
	f, err := os.OpenFile(d.opts.Path, flag, 0o644)
	if err != nil {
		return Permanent(fmt.Errorf("无法创建文件：%w", err))
	}
	if d.opts.AcceptFile != nil {
		if err := d.opts.AcceptFile(f); err != nil {
			f.Close()
			return err
		}
		if !resumable {
			if err := f.Truncate(0); err != nil {
				f.Close()
				return WriteError(err)
			}
		}
	}
	front := false
	if !resumable && size > 0 {
		front = setSparse(f) != nil // U 盘、移动硬盘常用的 exFAT 不支持稀疏文件
		if err := f.Truncate(size); err != nil {
			f.Close()
			return WriteError(err)
		}
	}
	d.fileMu.Lock()
	d.file, d.stopIO, d.flushErr = f, stopIO, nil
	d.fileMu.Unlock()

	if !d.started {
		d.started = true
		d.segs = initialSegments(size, d.ranges, d.opts.Conns, d.opts.MinSplit, front)
	}
	d.downloaded.Store(d.countDownloaded())
	return nil
}

// initialSegments 按连接数把文件平均分成几段。front：磁盘不支持稀疏文件，往后面写之前系统要把中间全填上零
// （几十 GB 的文件一开始要干等几分钟），这时切成小段、从前往后领；最多 512 段，因为进度要经常存盘。
func initialSegments(size int64, ranges bool, conns int, minSplit int64, front bool) []*segment {
	if size < 0 {
		return []*segment{{start: 0, end: unknownEnd}}
	}
	if size == 0 {
		return nil
	}
	n := 1
	if ranges {
		n = conns
		if limit := size / minSplit; int64(n) > limit {
			n = int(limit)
		}
		if n < 1 {
			n = 1
		}
		if front {
			n = max(n, int(size/max(16<<20, size/512)))
		}
	}
	part := size / int64(n)
	segs := make([]*segment, 0, n)
	for i := 0; i < n; i++ {
		start := int64(i) * part
		end := start + part
		if i == n-1 {
			end = size
		}
		segs = append(segs, &segment{start: start, end: end})
	}
	return segs
}

func (d *Download) resetToSingle() {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.ranges = false
	end := d.size
	if end < 0 {
		end = unknownEnd
	}
	d.segs = []*segment{{start: 0, end: end}}
	d.downloaded.Store(0)
}

func (d *Download) closeFile() error {
	d.fileMu.Lock()
	defer d.fileMu.Unlock()
	if d.file != nil {
		if d.flushErr == nil {
			d.flushErr = d.file.Sync() // 暂停和断网也要确认写入结果
		}
		if err := d.file.Close(); d.flushErr == nil {
			d.flushErr = err
		}
		d.file, d.stopIO = nil, nil
	}
	return d.flushErr
}

func fileSizeIs(path string, size int64) bool {
	fi, err := os.Stat(path)
	return err == nil && fi.Size() == size
}

func (d *Download) runWorkers(ctx context.Context) error {
	d.mu.Lock()
	n := d.opts.Conns
	if d.src.MaxConns > 0 && n > d.src.MaxConns {
		n = d.src.MaxConns
	}
	if !d.ranges {
		n = 1
	}
	d.mu.Unlock()

	wctx, cancel := context.WithCancelCause(ctx)
	defer cancel(nil)
	// 每轮独立。分段下载退回单连接时，不能沿用上一轮的信号。
	finished := make(chan struct{})
	var (
		wg       sync.WaitGroup
		once     sync.Once
		firstErr error
	)
	for i := 0; i < n; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if err := Guard("下载连接", func() error { return d.worker(wctx, n, finished) }); err != nil {
				once.Do(func() {
					firstErr = err
					cancel(err)
				})
			}
		}()
	}
	wg.Wait()
	if err := ctx.Err(); err != nil {
		return err
	}
	return firstErr
}

// 全部写完后，空闲和退避中的连接都不用再等。不要取消正在收尾的连接，仍要等它们交回错误。
func waitWorker(ctx context.Context, finished <-chan struct{}, delay time.Duration) bool {
	t := time.NewTimer(delay)
	defer t.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-finished:
		return false
	case <-t.C:
		return true
	}
}

func (d *Download) worker(ctx context.Context, n int, finished chan struct{}) error {
	var buf []byte
	fails := 0
	afterCut := false
	for {
		seg, wait := d.claim(n)
		if seg == nil {
			if !wait {
				return nil // 全部下完了
			}
			// 暂时没活：别的连接还在下，等一会儿看要不要接管拖后腿的连接
			if !waitWorker(ctx, finished, idleWait) {
				return ctx.Err()
			}
			continue
		}
		if buf == nil { // 真领到任务再分配，小文件通常只用得上一条连接
			buf = make([]byte, d.opts.BufSize)
		}
		progressed, gen, err := d.fetch(ctx, seg, buf, afterCut)
		d.release(seg, finished)
		if errors.Is(err, errStall) {
			d.mu.Lock()
			src := d.src
			d.mu.Unlock()
			d.stalled(src, progressed)
		}
		afterCut = false
		if err == nil {
			fails = 0
			continue
		}
		if ctx.Err() != nil {
			return ctx.Err()
		}
		if Offline(err) {
			return err // 交回队列等网络，保留已经写入的进度
		}
		kind := classify(err)
		switch kind {
		case kindSlowCut: // 被限速了：马上重连，不算失败
			afterCut = true
			continue
		case kindSlowRenew: // 重连也没用：换个下载地址
			if rerr := d.renew(ctx, gen); rerr != nil {
				return rerr
			}
			continue
		}
		if progressed {
			fails = 0
		}
		fails++
		if kind == kindFatal {
			return err
		}
		if kind == kindNoRange {
			return ErrNoRange
		}
		if fails > d.opts.MaxRetries {
			return fmt.Errorf("连续重试 %d 次仍失败：%w", d.opts.MaxRetries, err)
		}
		var delay time.Duration
		switch kind {
		case kindRefresh:
			if rerr := d.refresh(ctx, gen); rerr != nil {
				return rerr
			}
			continue
		case kindThrottle:
			delay = backoff(fails, 5*time.Second, 60*time.Second)
			if w := throttleWait(err); w > 0 {
				delay = w + time.Duration(rand.Int64N(int64(time.Second))) // 平台要求等多久就等多久
			}
		default:
			delay = backoff(fails, 500*time.Millisecond, 30*time.Second)
		}
		if !waitWorker(ctx, finished, delay) {
			return ctx.Err()
		}
	}
}

func backoff(attempt int, base, max time.Duration) time.Duration {
	d := base << (attempt - 1)
	if d > max || d <= 0 {
		d = max
	}
	return d/2 + time.Duration(rand.Int64N(int64(d/2)+1)) // 加随机抖动，避免所有连接同时重试
}

// claim 领取一段活：
//  1. 有没人负责的段就领它；
//  2. 否则把剩余最多的段劈成两半，领后半段；
//  3. 否则如果有拖后腿的连接，把它剩下的部分整个接过来（收尾阶段防止被一条慢连接拖住）；
//  4. 都没有：还有段在下载时返回 wait=true（等一会儿再看），全部下完返回 wait=false。
func (d *Download) claim(conns int) (seg *segment, wait bool) {
	d.mu.Lock()
	defer d.mu.Unlock()
	busy := false
	for _, s := range d.segs {
		if s.remaining() <= 0 {
			continue
		}
		if !s.busy {
			s.busy = true
			return s, false
		}
		busy = true
	}
	if !busy || !d.ranges {
		return nil, false
	}
	var best *segment
	for _, s := range d.segs {
		if s.busy && (best == nil || s.splittable() > best.splittable()) {
			best = s
		}
	}
	if best != nil && best.splittable() >= 2*d.opts.MinSplit {
		cur := best.end - best.splittable()
		mid := cur + best.splittable()/2
		mid -= mid % (64 * 1024) // 按 64KB 对齐，对磁盘更友好
		if mid > cur {
			ns := &segment{start: mid, end: best.end, busy: true}
			best.end = mid // 原来那条连接下到 mid 就会自动停下
			d.segs = append(d.segs, ns)
			return ns, false
		}
	}
	// 一整块一整块交数据的（Open，如 Telegram）不接管：它可能在排队，也可能正收到一半，换条连接只会从头再来
	if d.src.Open != nil {
		return nil, true
	}
	if s, stopped := d.stragglerLocked(conns); s != nil {
		cur := s.end - s.splittable()
		ns := &segment{start: cur, end: s.end, busy: true}
		if !stopped || s.recv.Load() == 0 {
			ns.patience = s.patience + 1
		}
		s.end = cur // 慢连接把已经收到的写完就停
		if s.wake != nil {
			s.wake()
		}
		d.segs = append(d.segs, ns)
		return ns, false
	}
	return nil, true
}

// stragglerLocked 找出拖后腿的连接：已经下了 stealMinAge 以上，
// 并且速度不到平均每条连接的 1/4，或者已经 stealIdle 没收到数据。
// stopped 表示它是没数据了，不只是慢。
func (d *Download) stragglerLocked(conns int) (worst *segment, stopped bool) {
	now := time.Now()
	elapsed := now.Sub(d.runStart).Seconds()
	if elapsed <= 0 || conns <= 0 {
		return nil, false
	}
	avgPerConn := float64(d.downloaded.Load()-d.runStartDownloaded) / elapsed / float64(conns)
	// 开了限速时连接会主动等待，“一阵子没数据”不能说明连接有问题
	checkIdle := d.opts.Limiter == nil || d.opts.Limiter.Rate() == 0
	var worstSpeed float64
	for _, s := range d.segs {
		if !s.busy || s.fetchStart.IsZero() || s.splittable() <= 0 {
			continue
		}
		more := min(s.patience, maxPatience)
		age := now.Sub(s.fetchStart)
		if age < stealMinAge<<more {
			continue
		}
		speed := float64(s.recv.Load()) / age.Seconds()
		idle := checkIdle && now.Sub(time.Unix(0, s.lastRecv.Load())) > stealIdle<<more
		if idle || (speed < avgPerConn/4 && s.splittable() >= stealMinBytes) {
			if worst == nil || speed < worstSpeed {
				worst, worstSpeed, stopped = s, speed, idle
			}
		}
	}
	return worst, stopped
}

func (d *Download) release(seg *segment, finished chan struct{}) {
	d.mu.Lock()
	defer d.mu.Unlock()
	seg.busy = false
	if seg.remaining() <= 0 {
		for i, s := range d.segs {
			if s == seg {
				d.segs = append(d.segs[:i], d.segs[i+1:]...)
				if len(d.segs) == 0 {
					close(finished) // 持锁移除最后一段，只会关闭一次
				}
				break
			}
		}
	}
}

// refresh 重新获取下载地址。多条连接同时发现地址失效时只刷新一次。
func (d *Download) refresh(ctx context.Context, gen int) error {
	d.refreshMu.Lock()
	defer d.refreshMu.Unlock()
	d.mu.Lock()
	cur := d.srcGen
	d.mu.Unlock()
	if cur != gen {
		return nil // 别的连接已经刷新过了
	}
	now := d.downloaded.Load()
	if now > d.refreshDownloaded {
		d.refreshCount = 0
	}
	d.refreshCount++
	d.refreshDownloaded = now
	if d.refreshCount > 3 {
		return errors.New("下载地址反复失效，请稍后重试")
	}
	src, err := d.getSource(ctx, true)
	if err != nil {
		return err
	}
	d.mu.Lock()
	defer d.mu.Unlock()
	if src.Size >= 0 && d.size >= 0 && src.Size != d.size {
		return Permanent(errors.New("服务器上的文件已经变化，请删除任务后重新下载"))
	}
	d.src = src
	d.srcGen++
	return nil
}

// renew 换一个下载地址（限速时用；地址本身没失效，所以不计入「反复失效」）。多条连接同时要换时只换一次。
func (d *Download) renew(ctx context.Context, gen int) error {
	d.refreshMu.Lock()
	defer d.refreshMu.Unlock()
	d.mu.Lock()
	cur := d.srcGen
	d.mu.Unlock()
	if cur != gen {
		return nil
	}
	src, err := d.getSource(ctx, true)
	if err != nil {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		return nil // 换不了就接着用原来的地址
	}
	d.mu.Lock()
	defer d.mu.Unlock()
	if src.Size >= 0 && d.size >= 0 && src.Size != d.size {
		return Permanent(errors.New("服务器上的文件已经变化，请删除任务后重新下载"))
	}
	d.src = src
	d.srcGen++
	return nil
}

// fetch 用一条连接下载 seg，直到这一段完成（段的结尾可能被其他连接劈走而提前结束）。
// afterCut：这条连接是刚因为限速断开后重连的（见 slowWatch）
func (d *Download) fetch(ctx context.Context, seg *segment, buf []byte, afterCut bool) (progressed bool, gen int, err error) {
	rctx, cancel := context.WithCancelCause(ctx)
	defer cancel(nil)
	d.mu.Lock()
	src, ranges := d.src, d.ranges
	gen = d.srcGen
	if !ranges && seg.done > 0 {
		// 不支持分段时只能从头再来
		d.downloaded.Add(-seg.done)
		seg.done = 0
	}
	pos, end := seg.start+seg.done, seg.end
	seg.writing = pos
	seg.wake = func() { cancel(errTaken) }
	whole := seg.start == 0 && (end == d.size || end == unknownEnd)
	now := time.Now()
	seg.fetchStart = now
	seg.recv.Store(0)
	seg.lastRecv.Store(now.UnixNano())
	d.mu.Unlock()
	if pos >= end {
		return false, gen, nil
	}

	// 这一段剩下的部分已经被别的连接接走了：自己这份收齐了，出什么错都不算错
	covered := func() bool {
		d.mu.Lock()
		defer d.mu.Unlock()
		return ctx.Err() == nil && pos >= seg.end
	}
	first := d.opts.StallTimeout
	if src.Open != nil {
		first = d.stallAfter(src)
	}
	stall := time.AfterFunc(first, func() { cancel(errStall) })
	defer stall.Stop()

	// 服务器限制单次请求大小时（如百度每次最多 4MB），这次请求只要一块，下完后由 worker 再发下一个请求
	limit := int64(unknownEnd)
	if ranges && src.MaxChunk > 0 && end != unknownEnd && end-pos > src.MaxChunk {
		limit = pos + src.MaxChunk
	}
	d.active.Add(1)
	defer d.active.Add(-1)
	var body io.ReadCloser
	if src.Open != nil {
		body, err = src.Open(rctx, pos, min(end, limit))
		if err != nil {
			if covered() {
				return false, gen, nil
			}
			return false, gen, wrapErr(ctx, rctx, err)
		}
	} else {
		body, err = d.request(rctx, src, pos, end, limit, ranges, whole)
		if err != nil {
			if covered() {
				return false, gen, nil
			}
			if rctx.Err() != nil {
				return false, gen, wrapErr(ctx, rctx, err)
			}
			return false, gen, err
		}
	}
	defer body.Close()

	var stream cipher.Stream
	if src.Decrypt != nil {
		stream = src.Decrypt(pos)
	}
	watch := d.newSlowWatch(src, afterCut)
	for {
		d.mu.Lock()
		end = min(seg.end, limit)
		d.mu.Unlock()
		if pos >= end {
			return progressed, gen, nil
		}
		want := int64(len(buf))
		if end-pos < want {
			want = end - pos
		}
		n, rerr := d.fill(rctx, src, body, buf[:want], stall, seg, pos, watch)
		if n > 0 {
			d.mu.Lock()
			end = min(seg.end, limit) // 读的过程中这一段可能被别的连接劈走了一半
			w := int64(n)
			if pos+w > end {
				w = end - pos
			}
			if w > 0 {
				seg.writing = pos + w // 先登记，防止别的连接从这块数据中间劈开
			}
			d.mu.Unlock()
			if w > 0 {
				if stream != nil {
					stream.XORKeyStream(buf[:w], buf[:w])
				}
				if _, werr := d.file.WriteAt(buf[:w], pos); werr != nil {
					return progressed, gen, WriteError(werr)
				}
				pos += w
				progressed = true
				d.mu.Lock()
				seg.done = pos - seg.start
				d.mu.Unlock()
				d.downloaded.Add(w)
			}
		}
		if rerr != nil {
			if covered() {
				return progressed, gen, nil
			}
			if errors.Is(rerr, io.EOF) {
				if end == unknownEnd { // 大小未知的流式下载：读到结尾就是完成
					d.mu.Lock()
					seg.end = pos
					d.size = pos
					d.mu.Unlock()
					return progressed, gen, nil
				}
				if pos >= end {
					return progressed, gen, nil
				}
				return progressed, gen, errPrematureEOF
			}
			return progressed, gen, wrapErr(ctx, rctx, rerr)
		}
	}
}

// request 发一个 HTTP（Range）请求，返回从 pos 开始的数据流。
func (d *Download) request(ctx context.Context, src *Source, pos, end, limit int64, ranges, whole bool) (io.ReadCloser, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, src.URL, nil)
	if err != nil {
		return nil, Permanent(err)
	}
	for k, v := range src.Header {
		req.Header[k] = append([]string(nil), v...)
	}
	if ranges {
		if end == unknownEnd {
			req.Header.Set("Range", fmt.Sprintf("bytes=%d-", pos))
		} else {
			req.Header.Set("Range", fmt.Sprintf("bytes=%d-%d", pos, min(end, limit)-1))
		}
	}
	resp, err := doDownloadRequest(d.opts.Client, req)
	if err != nil {
		return nil, err
	}
	switch resp.StatusCode {
	case http.StatusPartialContent:
		if start, _, ok := parseContentRange(resp.Header.Get("Content-Range")); !ok || start != pos {
			resp.Body.Close()
			return nil, fmt.Errorf("服务器返回的数据范围不对（应从 %d 开始）", pos)
		}
	case http.StatusOK:
		if pos != 0 || (ranges && !whole) {
			resp.Body.Close()
			return nil, ErrNoRange
		}
	default:
		resp.Body.Close()
		return nil, &HTTPError{Code: resp.StatusCode, Status: resp.Status}
	}
	return resp.Body, nil
}

// fill 尽量把 buf 读满（读到结尾、出错、收了 flushEvery 还没满、或这一段已被别的连接接管到 pos+n 之前时提前返回）。
func (d *Download) fill(ctx context.Context, src *Source, r io.Reader, buf []byte, stall *time.Timer, seg *segment, pos int64,
	watch *slowWatch) (int, error) {
	n := 0
	start := time.Now()
	for n < len(buf) {
		k, err := r.Read(buf[n:])
		now := time.Now()
		if k > 0 {
			n += k
			seg.recv.Add(int64(k))
			seg.lastRecv.Store(now.UnixNano())
			if d.opts.Counter != nil {
				d.opts.Counter.Add(int64(k))
			}
			if watch != nil {
				if cut := watch.add(k); cut != nil {
					return n, cut // 已经读到的这 n 字节照常写盘，然后重连
				}
			}
			d.mu.Lock()
			seg.writing = pos + int64(n) // 登记已经收到哪了：拆分、接管从这里之后劈
			end := seg.end
			d.mu.Unlock()
			if pos+int64(n) >= end {
				if d.opts.Limiter != nil {
					d.opts.Limiter.Take(k) // 不用等，但要算进限速里，别的连接会因此慢一点
				}
				return n, nil // 这一段的结尾已经到了（可能被拆分或接管），不用再读
			}
			if d.opts.Limiter != nil {
				stall.Stop() // 限速等待不算卡死
				werr := d.opts.Limiter.WaitN(ctx, k)
				if werr != nil {
					return n, werr
				}
			}
			stall.Reset(d.stallAfter(src))
		}
		if err != nil {
			return n, err
		}
		if now.Sub(start) >= flushEvery {
			return n, nil
		}
	}
	return n, nil
}

func wrapErr(parent, rctx context.Context, err error) error {
	if parent.Err() != nil {
		return parent.Err()
	}
	if errors.Is(context.Cause(rctx), errStall) {
		return errStall
	}
	return err
}
