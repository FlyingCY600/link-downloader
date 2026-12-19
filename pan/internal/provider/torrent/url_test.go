package torrent

import (
	"bytes"
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"sync/atomic"
	"testing"
	"time"

	"pandl/internal/share"
)

type urlProbe func(*http.Request) (*http.Response, error)

func (probe urlProbe) RoundTrip(req *http.Request) (*http.Response, error) { return probe(req) }

// 确认客户端已经开始读取，避免只测到了还没收到响应头时的取消。
type urlBody struct {
	io.ReadCloser
	started chan struct{}
}

func (b *urlBody) Read(p []byte) (int, error) {
	n, err := b.ReadCloser.Read(p)
	if n > 0 && b.started != nil {
		close(b.started)
		b.started = nil
	}
	return n, err
}

func TestURLRequestDeadline(t *testing.T) {
	m := New(t.TempDir(), &http.Client{Transport: urlProbe(func(req *http.Request) (*http.Response, error) {
		if limit, ok := req.Context().Deadline(); !ok || time.Until(limit) > metadataTimeout {
			t.Error("等待种子网址的连接和完整响应需要有超时")
		}
		return nil, context.DeadlineExceeded
	})})
	defer m.Close()
	link := share.Link{Provider: ProviderID, URL: "https://example.invalid/sample.torrent", Extra: map[string]string{"kind": "url"}}
	if _, err := m.metainfo(context.Background(), link); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("连接超时没有传回：%v", err)
	}
}

// 种子网址既可能卡在响应头，也可能收到部分内容后停住。界面的取消和超时都要能结束读取。
func TestURLStopAndRetry(t *testing.T) {
	var buf bytes.Buffer
	mi := cacheSample(t, "v1", []byte("one"))
	if err := mi.Write(&buf); err != nil {
		t.Fatal(err)
	}
	for _, phase := range []string{"beforeHeaders", "partialBody", "waitingEOF"} {
		t.Run(phase, func(t *testing.T) {
			started := make(chan struct{})
			stopped := make(chan struct{})
			unblock := make(chan struct{})
			var first atomic.Bool
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if first.Swap(true) {
					w.Write(buf.Bytes())
					return
				}
				if phase != "beforeHeaders" {
					n := buf.Len()
					if phase == "partialBody" {
						n /= 2
					}
					w.Write(buf.Bytes()[:n])
					w.(http.Flusher).Flush()
				} else {
					close(started)
				}
				select {
				case <-r.Context().Done():
					close(stopped)
				case <-unblock:
				}
			}))
			defer srv.Close()
			defer close(unblock)
			m := New(t.TempDir(), srv.Client())
			defer m.Close()
			tr := m.http.Transport
			m.http.Transport = urlProbe(func(req *http.Request) (*http.Response, error) {
				res, err := tr.RoundTrip(req)
				if err == nil && phase != "beforeHeaders" {
					res.Body = &urlBody{res.Body, started}
				}
				return res, err
			})
			link := share.Link{Provider: ProviderID, URL: srv.URL, Extra: map[string]string{"kind": "url"}}
			result := make(chan error, 1)
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			go func() {
				_, err := m.metainfo(ctx, link)
				result <- err
			}()
			select {
			case <-started:
			case <-time.After(3 * time.Second):
				t.Fatal("没有发起请求")
			}
			cancel()
			select {
			case err := <-result:
				if !errors.Is(err, context.Canceled) {
					t.Fatalf("取消未正确传回：%v", err)
				}
			case <-time.After(3 * time.Second):
				t.Fatal("卡住后不能取消")
			}
			select {
			case <-stopped:
			case <-time.After(3 * time.Second):
				t.Fatal("取消后仍保持连接")
			}
			if _, err := os.Stat(m.cachePath(mi.HashInfoBytes())); !errors.Is(err, os.ErrNotExist) {
				t.Fatal("保存了未读完的缓存")
			}
			m.http.Transport = tr
			retry, stop := context.WithTimeout(context.Background(), 3*time.Second)
			defer stop()
			got, err := m.metainfo(retry, link)
			if err != nil || !bytes.Equal(got.InfoBytes, mi.InfoBytes) {
				t.Fatalf("重试不能重新读取完整种子：%v", err)
			}
		})
	}
}
