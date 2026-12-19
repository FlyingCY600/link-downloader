package engine

import (
	"context"
	"errors"
	"fmt"
	"strconv"
	"sync"
	"time"
)

// Space 管「先临时转存到自己网盘、下完再删」的空间（夸克；百度非会员的大文件）。
//
// 很多人的网盘只有十几二十 GB，一次选好几个大文件时不能一股脑全转存过去：空间不够的先等前面的下完、删掉临时文件，
// 腾出地方再转存下一个。转存一个一个来（查空间 → 转存），免得几个任务同时看到「还够」、一起转存就超了。
type Space struct {
	// Keeps：临时文件下完只能放进回收站，回收站也占空间（PikPak）：等别的文件下完也腾不出地方，不够就直接说。
	Keeps bool

	once sync.Once
	turn chan struct{} // 当锁用，等的时候能取消
	wake chan struct{} // 删掉临时文件时叫醒正在等空间的任务

	mu      sync.Mutex
	held    map[string]hold
	freed   time.Time // 上次删掉临时文件的时间
	freeing int64     // 刚删掉、剩余空间里可能还没算上的大小
}

type hold struct {
	ctx  context.Context // 任务的：暂停、出错、下完时会取消
	size int64
}

// ErrFull 由转存函数返回，表示网盘说空间不够（查到的剩余空间可能不准）。
var ErrFull = errors.New("网盘空间不足")

// FullError 表示空间不够，而且等也没用（没有正在下的临时文件会腾出空间）。
type FullError struct {
	Need, Free int64 // Free 查不到为 -1
}

func (e *FullError) Error() string { return ErrFull.Error() }
func (e *FullError) Unwrap() error { return ErrFull }

// Text 是给用户看的说明：drive 是网盘名，total 是网盘总容量（不知道为 0），
// leftovers 是网盘里还有几个没下完的任务留下的临时文件（暂停、失败的，也占着空间）。
func (e *FullError) Text(drive string, total int64, leftovers int) string {
	if total > 0 && e.Need > total {
		return fmt.Sprintf("这个文件（%s）比你%s的总容量（%s）还大，没法先转存再下载，要先给网盘扩容", HumanSize(e.Need), drive, HumanSize(total))
	}
	s := drive + "剩余空间不足"
	if e.Free >= 0 {
		s += fmt.Sprintf("：这个文件 %s，你的网盘只剩 %s", HumanSize(e.Need), HumanSize(e.Free))
	}
	s += "。下载前要先临时转存到你的网盘。"
	if drive == "百度网盘" {
		s += "百度临时副本会保留，请手动核对并清理不再需要的副本"
	} else if leftovers > 0 {
		s += fmt.Sprintf("网盘里还有 %d 个没下完的任务（暂停、失败的）的临时文件占着空间：先把它们下完，或者删掉那些任务；"+
			"也可以在%s App 里删掉一些文件", leftovers, drive)
	} else {
		s += "请在" + drive + " App 里删掉一些文件"
	}
	if e.Free >= 0 {
		s += fmt.Sprintf("，腾出至少 %s", HumanSize(e.Need-e.Free))
	}
	return s + "，再点「重试」"
}

// HumanSize 把字节数写成 1.23 GB 这样。
func HumanSize(n int64) string {
	switch {
	case n >= 1<<40:
		return strconv.FormatFloat(float64(n)/(1<<40), 'f', 2, 64) + " TB"
	case n >= 1<<30:
		return strconv.FormatFloat(float64(n)/(1<<30), 'f', 2, 64) + " GB"
	case n >= 1<<20:
		return strconv.FormatFloat(float64(n)/(1<<20), 'f', 1, 64) + " MB"
	}
	return strconv.FormatInt(n>>10, 10) + " KB"
}

var (
	// spacePoll 是等空间时多久再查一次（临时文件删掉时会马上叫醒，这只是兜底：比如用户自己删了别的文件）。
	spacePoll = 10 * time.Second
	// 网盘删文件是异步的：刚删掉时剩余空间可能还没变，这段时间里隔 settlePoll 再查，别急着说空间不够。
	spaceSettle = 20 * time.Second
	settlePoll  = 2 * time.Second
)

func (s *Space) init() {
	s.once.Do(func() {
		s.turn = make(chan struct{}, 1)
		s.wake = make(chan struct{})
		s.held = map[string]hold{}
	})
}

// Hold 登记一个正在下载的临时文件（继续以前没下完的任务时用；新转存的 Save 会自己登记）。
func (s *Space) Hold(ctx context.Context, key string, size int64) {
	s.init()
	s.mu.Lock()
	s.held[key] = hold{ctx, size}
	s.mu.Unlock()
}

// Release 在临时文件删掉以后调用，叫醒正在等空间的任务。
func (s *Space) Release(key string) {
	s.init()
	s.mu.Lock()
	if time.Since(s.freed) >= spaceSettle {
		s.freeing = 0
	}
	s.freeing += s.held[key].size
	delete(s.held, key)
	s.freed = time.Now()
	close(s.wake)
	s.wake = make(chan struct{})
	s.mu.Unlock()
}

// busy 返回正在下载的临时文件一共占了多少（暂停、出错的不算：它们不会很快腾出空间），以及是不是刚删过临时文件。
func (s *Space) busy() (total int64, settling bool, wake <-chan struct{}) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for k, h := range s.held {
		if h.ctx.Err() != nil {
			delete(s.held, k)
			continue
		}
		total += h.size
	}
	return total, time.Since(s.freed) < spaceSettle, s.wake
}

// Busy 返回正在下载的临时文件一共占了多少：它们下完就删，会腾出来（刚删掉、网盘可能还没算上的也算）。
func (s *Space) Busy() int64 {
	s.init()
	total, settling, _ := s.busy()
	if settling {
		s.mu.Lock()
		total += s.freeing
		s.mu.Unlock()
	}
	return total
}

// Save 等到空间够了再转存。free 查剩余空间（查不到就当够，直接试）；save 转存，返回临时文件的键；
// waiting 在要等的时候调用（告诉界面在等什么）。等也没用时返回 *FullError。
func (s *Space) Save(ctx context.Context, need int64, free func(context.Context) (int64, error),
	save func(context.Context) (string, error), waiting func()) error {
	s.init()
	for {
		select {
		case s.turn <- struct{}{}:
		case <-ctx.Done():
			return ctx.Err()
		}
		left, err := free(ctx)
		if err != nil {
			left = -1
		}
		full := left >= 0 && left < need
		if !full {
			var key string
			// 保留副本且不提供占位键时，不把这些字节算作即将释放的空间。
			if key, err = save(ctx); err == nil && !(s.Keeps && key == "") {
				s.Hold(ctx, key, need)
			}
			full = errors.Is(err, ErrFull)
		}
		total, settling, wake := s.busy()
		<-s.turn
		if !full {
			return err
		}
		if s.Keeps {
			return &FullError{Need: need, Free: left}
		}
		poll := spacePoll
		if settling {
			poll = settlePoll
		} else if total == 0 || (left >= 0 && left+total < need) { // 正在下的那些都删掉以后还是不够：不用等了
			return &FullError{Need: need, Free: left}
		}
		waiting()
		t := time.NewTimer(poll)
		select {
		case <-ctx.Done():
			t.Stop()
			return ctx.Err()
		case <-wake:
			t.Stop()
		case <-t.C:
		}
	}
}
