package engine

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestKeptCopyDoesNotPromiseSpace(t *testing.T) {
	s := Space{Keeps: true}
	left := int64(10)
	save := func(ctx context.Context) (string, error) {
		left -= 8
		return "", nil
	}
	run := func() error {
		return s.Save(context.Background(), 8, func(context.Context) (int64, error) { return left, nil }, save, func() { t.Fatal("不该等自动释放") })
	}
	if err := run(); err != nil || s.Busy() != 0 {
		t.Errorf("已保留的副本不应算作可释放空间: %v %d", err, s.Busy())
	}
	if err := run(); !errors.Is(err, ErrFull) || left != 2 {
		t.Fatalf("余额不足应停下来: %v %d", err, left)
	}
}

// drive 是一个假网盘：总共 cap 这么大
type drive struct {
	mu        sync.Mutex
	cap, used int64
	peak      int64
	overflow  bool
}

func (d *drive) free(context.Context) (int64, error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.cap - d.used, nil
}

func (d *drive) save(name string, n int64) func(context.Context) (string, error) {
	return func(context.Context) (string, error) {
		d.mu.Lock()
		defer d.mu.Unlock()
		if d.used+n > d.cap {
			d.overflow = true
			return "", ErrFull
		}
		d.used += n
		d.peak = max(d.peak, d.used)
		return name, nil
	}
}

func (d *drive) del(n int64) { d.mu.Lock(); d.used -= n; d.mu.Unlock() }

// 20 GB 的网盘同时下 6 个 8 GB 的文件：排队一个一个来，全部能下完，从来不超
func TestSpaceQueues(t *testing.T) {
	var s Space
	d := &drive{cap: 20}
	var wg sync.WaitGroup
	var waited atomic.Int64
	for i := range 6 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			name := fmt.Sprint(i)
			if err := s.Save(ctx, 8, d.free, d.save(name, 8), func() { waited.Add(1) }); err != nil {
				t.Errorf("第 %d 个：%v", i, err)
				return
			}
			time.Sleep(20 * time.Millisecond) // 下载
			d.del(8)
			s.Release(name)
		}()
	}
	done := make(chan struct{})
	go func() { wg.Wait(); close(done) }()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("卡住了：下完的没有叫醒在等的")
	}
	if d.overflow || d.peak > 16 || waited.Load() == 0 {
		t.Fatalf("超了 %v，最多占 %d，等过 %d 次", d.overflow, d.peak, waited.Load())
	}
}

func fastSpace(t *testing.T, poll, settle, settleEvery time.Duration) {
	a, b, c := spacePoll, spaceSettle, settlePoll
	spacePoll, spaceSettle, settlePoll = poll, settle, settleEvery
	t.Cleanup(func() { spacePoll, spaceSettle, settlePoll = a, b, c })
}

// 网盘删文件是异步的：刚下完删掉时查到的剩余空间还没变，不能马上说空间不够
func TestSpaceSettles(t *testing.T) {
	fastSpace(t, time.Hour, 300*time.Millisecond, 10*time.Millisecond)
	var s Space
	d := &drive{cap: 10}
	ctx, stop := context.WithCancel(context.Background())
	defer stop()
	if err := s.Save(ctx, 8, d.free, d.save("a", 8), nil); err != nil {
		t.Fatal(err)
	}
	go func() {
		s.Release("a") // 说删了，其实过一会儿才真的腾出来
		time.Sleep(80 * time.Millisecond)
		d.del(8)
	}()
	if err := s.Save(context.Background(), 8, d.free, d.save("b", 8), func() {}); err != nil {
		t.Fatal("刚删掉就说空间不够：", err)
	}
	// 一直没腾出来：过了这段时间就不等了
	s.Release("b")
	t0 := time.Now()
	var fe *FullError
	if err := s.Save(context.Background(), 8, d.free, d.save("c", 8), func() {}); !errors.As(err, &fe) || time.Since(t0) < 200*time.Millisecond {
		t.Fatal(err, time.Since(t0))
	}
}

// 等也没用的：比整个网盘还大 / 占着空间的任务已经暂停了
func TestSpaceFull(t *testing.T) {
	var s Space
	d := &drive{cap: 20}
	never := func() { t.Error("不该等") }
	var fe *FullError
	if err := s.Save(context.Background(), 30, d.free, d.save("big", 30), never); !errors.As(err, &fe) || fe.Free != 20 || fe.Need != 30 || !errors.Is(err, ErrFull) {
		t.Fatal(err)
	}
	ctx, pause := context.WithCancel(context.Background())
	if err := s.Save(ctx, 15, d.free, d.save("a", 15), never); err != nil {
		t.Fatal(err)
	}
	pause()
	if err := s.Save(context.Background(), 10, d.free, d.save("b", 10), never); !errors.As(err, &fe) || fe.Free != 5 {
		t.Fatal("占着空间的任务已经暂停，不该一直等：", err)
	}
	// 继续下那个任务（Hold）：又可以等它了
	ctx2, stop := context.WithCancel(context.Background())
	defer stop()
	s.Hold(ctx2, "a", 15)
	got := make(chan error, 1)
	waiting := make(chan struct{}, 9)
	go func() {
		got <- s.Save(context.Background(), 10, d.free, d.save("b", 10), func() { waiting <- struct{}{} })
	}()
	<-waiting
	d.del(15)
	s.Release("a")
	if err := <-got; err != nil {
		t.Fatal(err)
	}
}

// 在等的时候暂停：马上停，不占着位置
func TestSpaceCancel(t *testing.T) {
	var s Space
	d := &drive{cap: 10}
	hold, stop := context.WithCancel(context.Background())
	defer stop()
	if err := s.Save(hold, 8, d.free, d.save("a", 8), nil); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	if err := s.Save(ctx, 5, d.free, d.save("b", 5), cancel); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	if err := s.Save(context.Background(), 2, d.free, d.save("c", 2), nil); err != nil {
		t.Fatal("取消后别的任务转存不了：", err)
	}
}

// 剩余空间查不到就直接试；网盘说满了，也能等别的下完再来
func TestSpaceUnknownFree(t *testing.T) {
	var s Space
	d := &drive{cap: 10}
	unknown := func(context.Context) (int64, error) { return 0, errors.New("查不到") }
	ctx, stop := context.WithCancel(context.Background())
	defer stop()
	if err := s.Save(ctx, 8, unknown, d.save("a", 8), nil); err != nil {
		t.Fatal(err)
	}
	err := s.Save(context.Background(), 5, unknown, d.save("b", 5), func() { d.del(8); go s.Release("a") })
	if err != nil {
		t.Fatal(err)
	}
	boom := errors.New("别的错")
	if err := s.Save(ctx, 1, d.free, func(context.Context) (string, error) { return "", boom }, nil); err != boom {
		t.Fatal(err)
	}
}
