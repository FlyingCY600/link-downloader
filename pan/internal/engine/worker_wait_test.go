package engine

import (
	"bytes"
	"context"
	"errors"
	"io"
	"path/filepath"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"
)

// 用虚拟时钟保证其它连接已经睡着，再让唯一的写入者拿到数据。
// 测的是最后一段写完后还有没有多等定时器，不受机器负载和磁盘速度影响。
func TestWorkerWaitsOnlyWhileIncomplete(t *testing.T) {
	const latency = 10 * time.Millisecond
	data := bytes.Repeat([]byte("0123456789abcdef"), 4096)
	for _, tc := range []struct {
		name     string
		conns    int
		throttle bool
	}{
		{"idle", 8, false},
		{"backoff", 2, true},
		{"must_retry", 1, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "out")
			synctest.Test(t, func(t *testing.T) {
				var calls atomic.Int32
				src := func(context.Context, bool) (*Source, error) {
					return &Source{Size: int64(len(data)), Open: func(_ context.Context, off, end int64) (io.ReadCloser, error) {
						if calls.Add(1) == 1 && tc.throttle {
							return nil, &ThrottleError{Wait: time.Minute}
						}
						time.Sleep(latency)
						return io.NopCloser(bytes.NewReader(data[off:end])), nil
					}}, nil
				}
				opts := Options{Path: path, Conns: tc.conns}
				if tc.throttle {
					opts.MinSplit = int64(len(data) / 2) // 两条连接时另一条能在写完自己那段后补齐第一段
				}
				d := New(opts, src, State{})
				start := time.Now()
				if err := d.Run(context.Background()); err != nil {
					t.Fatal(err)
				}
				elapsed := time.Since(start)
				checkFile(t, path, data)
				if d.Downloaded() != int64(len(data)) || len(d.State().Segments) != 0 {
					t.Fatalf("下载进度不完整：%+v", d.State())
				}
				if tc.conns == 1 {
					if elapsed < time.Minute+latency || calls.Load() != 2 {
						t.Fatalf("还缺数据时必须按要求等待后再重试：%v，%d 次", elapsed, calls.Load())
					}
					return
				}
				wantTime, wantCalls := latency, int32(1)
				if tc.throttle {
					wantTime, wantCalls = 2*latency, 3
				}
				if elapsed != wantTime || calls.Load() != wantCalls {
					t.Fatalf("数据在 %v 内已写完，实际等了 %v，请求 %d 次", wantTime, elapsed, calls.Load())
				}
			})
		})
	}
}

// 别的连接正退避，补最后一段时被取消或写不进磁盘，不能误报完成。
func TestWorkerBackoffKeepsLastError(t *testing.T) {
	for _, reason := range []string{"cancel", "write"} {
		t.Run(reason, func(t *testing.T) {
			opts := Options{Path: filepath.Join(t.TempDir(), "out"), Conns: 2, MinSplit: 32 << 10}
			synctest.Test(t, func(t *testing.T) {
				ctx, cancel := context.WithCancel(context.Background())
				defer cancel()
				var d *Download
				var calls atomic.Int32
				data := make([]byte, 64<<10)
				d = New(opts, func(context.Context, bool) (*Source, error) {
					return &Source{Size: int64(len(data)), Open: func(_ context.Context, off, end int64) (io.ReadCloser, error) {
						switch calls.Add(1) {
						case 1:
							return nil, &ThrottleError{Wait: time.Minute}
						case 2:
							time.Sleep(10 * time.Millisecond)
						case 3:
							if reason == "cancel" {
								cancel()
								return nil, ctx.Err()
							}
							_ = d.file.Close() // 只关闭本次测试创建的输出文件
						}
						return io.NopCloser(bytes.NewReader(data[off:end])), nil
					}}, nil
				}, State{})
				err := d.Run(ctx)
				var writeErr *DiskWriteError
				if reason == "cancel" && !errors.Is(err, context.Canceled) || reason == "write" && !errors.As(err, &writeErr) {
					t.Fatalf("没有保留原来的错误：%v", err)
				}
				wantBytes, wantSegments := opts.MinSplit, 1
				if reason == "write" {
					// 句柄已经失效，连前一段也没有刷盘凭据，不能留下可续传进度。
					wantBytes, wantSegments = 0, 0
					if d.State().Started {
						t.Fatal("无法刷盘却记为可续传")
					}
				}
				if calls.Load() != 3 || d.Downloaded() != wantBytes || len(d.State().Segments) != wantSegments {
					t.Fatalf("最后一段失败后进度不对：%+v，请求 %d 次", d.State(), calls.Load())
				}
			})
		})
	}
}

// 默认 8 条连接，一份 64 KiB 小文件，只够一条连接领到任务。
func BenchmarkSmallFileWorkers(b *testing.B) {
	data := make([]byte, 64<<10)
	src := func(context.Context, bool) (*Source, error) {
		return &Source{Size: int64(len(data)), Open: func(_ context.Context, off, end int64) (io.ReadCloser, error) {
			time.Sleep(10 * time.Millisecond)
			return io.NopCloser(bytes.NewReader(data[off:end])), nil
		}}, nil
	}
	opts := Options{Path: filepath.Join(b.TempDir(), "out"), Conns: 8}
	b.ReportAllocs()
	for b.Loop() {
		if err := New(opts, src, State{}).Run(context.Background()); err != nil {
			b.Fatal(err)
		}
	}
}
