package engine

import (
	"bytes"
	"context"
	"errors"
	"io"
	"net"
	"os"
	"path/filepath"
	"syscall"
	"testing"
)

type routeLost struct{}

func (routeLost) Read([]byte) (int, error) {
	return 0, &net.OpError{Op: "read", Net: "tcp", Err: syscall.ENETUNREACH}
}

type beforeFlush struct {
	io.Reader
	finish func() error
}

func (r beforeFlush) Close() error { return r.finish() }

func TestFlushFailureResume(t *testing.T) {
	for _, tc := range []struct {
		name                  string
		cut, lost, checkpoint bool
	}{
		{"断网已刷盘", true, false, true},
		{"断网时盘也断开", true, true, true},
		{"断网后收尾刷盘失败", true, true, false},
		{"最后一段写完才断盘", false, true, true},
		{"完成时收尾刷盘失败", false, true, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			neighbor := filepath.Join(dir, "out.bin")
			if err := os.WriteFile(neighbor, []byte("keep"), 0o600); err != nil {
				t.Fatal(err)
			}
			opts := Options{Path: neighbor + ".pandl", Conns: 1, BufSize: 4096}
			data := bytes.Repeat([]byte("sample-data"), 4096)
			stop := len(data)
			if tc.cut {
				stop = 16384
			}
			var d *Download
			var snapshot State
			var injectErr error
			d = New(opts, func(context.Context, bool) (*Source, error) {
				return &Source{Size: int64(len(data)), Open: func(context.Context, int64, int64) (io.ReadCloser, error) {
					var body io.Reader = bytes.NewReader(data[:stop])
					if tc.cut {
						body = io.MultiReader(body, routeLost{})
					}
					return beforeFlush{body, func() error {
						if tc.lost {
							// 只操作测试目录内引擎刚创建的临时文件。模拟预分配大小不变，
							// 缓冲中的数据丢失，已失效的句柄无法刷盘。
							if _, err := d.file.WriteAt(make([]byte, stop), 0); err != nil {
								injectErr = err
							} else {
								injectErr = d.file.Close()
							}
						}
						if tc.checkpoint {
							snapshot = d.Checkpoint()
						}
						return nil
					}}, nil
				}}, nil
			}, State{})
			err := d.Run(context.Background())
			if injectErr != nil {
				t.Fatal(injectErr)
			}
			var disk *DiskWriteError
			if tc.lost && (!errors.As(err, &disk) || Offline(err)) {
				t.Errorf("断盘不应只报断网或完成，实际为 %v", err)
			} else if !tc.lost && !Offline(err) {
				t.Fatalf("只断网时应等待网络，实际为 %v", err)
			}
			for _, saved := range []State{snapshot, d.State()} {
				if tc.lost && saved.Started && (len(saved.Segments) == 0 || saved.Segments[0].Start+saved.Segments[0].Done > 0) {
					t.Errorf("刷盘失败仍保存了不可信的进度：%+v", saved)
				}
			}
			start := int64(-1)
			retry := New(opts, func(context.Context, bool) (*Source, error) {
				return &Source{Size: int64(len(data)), Open: func(_ context.Context, off, end int64) (io.ReadCloser, error) {
					start = off
					return io.NopCloser(bytes.NewReader(data[off:end])), nil
				}}, nil
			}, d.State())
			if err := retry.Run(context.Background()); err != nil {
				t.Fatal(err)
			}
			if tc.lost && start != 0 || !tc.lost && start != int64(stop) {
				t.Errorf("恢复起点 %d 不对", start)
			}
			checkFile(t, neighbor, []byte("keep"))
			checkFile(t, opts.Path, data)
		})
	}
}
