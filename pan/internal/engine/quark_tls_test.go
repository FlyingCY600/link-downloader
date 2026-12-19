package engine

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/binary"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

const testQuarkURL = "https://dl-pc-sz.drive.quark.cn/private/name.bin?sign=secret"

// 使用下载器自己的 HTTP 传输层，但所有连接都只允许拨到测试监听的本机端口。
func localDownloadClient(t *testing.T, addr, proxy string) *http.Client {
	t.Helper()
	client, err := NewHTTPClient(proxy)
	if err != nil {
		t.Fatal(err)
	}
	tr := client.Transport.(*http.Transport)
	if proxy == "" {
		tr.Proxy = nil
	}
	tr.DialContext = func(ctx context.Context, _, _ string) (net.Conn, error) {
		return (&net.Dialer{}).DialContext(ctx, "tcp4", addr)
	}
	client.Timeout = 5 * time.Second
	t.Cleanup(client.CloseIdleConnections)
	return client
}

// 读完 TLS ClientHello 才关闭，分别模拟 EOF、TCP 重置及用户在握手时取消。
func breakHandshake(t *testing.T, reset bool, cancel context.CancelFunc) string {
	t.Helper()
	ln, err := net.ListenTCP("tcp4", &net.TCPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	done := make(chan struct{})
	go func() {
		defer close(done)
		for {
			conn, err := ln.AcceptTCP()
			if err != nil {
				return
			}
			_ = conn.SetDeadline(time.Now().Add(5 * time.Second))
			var header [5]byte
			if _, err := io.ReadFull(conn, header[:]); err != nil || header[0] != 22 {
				t.Errorf("未收到 TLS 握手记录：%v", err)
			} else if _, err := io.CopyN(io.Discard, conn, int64(binary.BigEndian.Uint16(header[3:]))); err != nil {
				t.Errorf("握手记录不完整：%v", err)
			}
			if cancel != nil {
				cancel()
			}
			if reset {
				if err := conn.SetLinger(0); err != nil {
					t.Error(err)
				}
			}
			conn.Close()
		}
	}()
	t.Cleanup(func() {
		ln.Close()
		<-done
	})
	return ln.Addr().String()
}

func TestQuarkDownloadHandshakeInterrupted(t *testing.T) {
	for _, mode := range []string{"eof", "reset"} {
		t.Run(mode, func(t *testing.T) {
			c := localDownloadClient(t, breakHandshake(t, mode == "reset", nil), "")
			d := New(Options{Client: c, Path: filepath.Join(t.TempDir(), "test.part"), Conns: 1, MaxRetries: 1},
				staticSource(testQuarkURL, 8), State{})
			err := d.Run(context.Background())
			if err == nil || d.Downloaded() != 0 || Offline(err) || NetworkTimeout(err) || IsPermanent(err) {
				t.Fatalf("握手中断不能判为下载成功、整机离线或永久失败：%v", err)
			}
			shown := Friendly(err)
			t.Logf("%s：%v", mode, shown)
			var ne *NetError
			if !errors.As(shown, &ne) || ne.Proxy || !errors.Is(shown, err) ||
				!strings.Contains(shown.Error(), "夸克") || !strings.Contains(shown.Error(), "握手") ||
				!strings.Contains(shown.Error(), "TUN") || !strings.Contains(shown.Error(), "分流") ||
				strings.Contains(shown.Error(), "secret") || strings.Contains(shown.Error(), "private") {
				t.Fatalf("没有准确提示下载握手中断及可能的分流问题：%v", shown)
			}
			if mode == "eof" && !errors.Is(err, io.EOF) {
				t.Fatalf("原始 EOF 丢失：%v", err)
			}
		})
	}
}

func TestQuarkHandshakeControls(t *testing.T) {
	for _, mode := range []string{"after_tls", "certificate", "other_host", "https_proxy", "cancel"} {
		t.Run(mode, func(t *testing.T) {
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			raw := testQuarkURL
			var c *http.Client
			switch mode {
			case "after_tls", "certificate":
				// 握手通过后收到请求，但没有响应头就断开，Go 也会报 EOF。
				srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					conn, _, err := w.(http.Hijacker).Hijack()
					if err != nil {
						t.Error(err)
						return
					}
					conn.Close()
				}))
				defer srv.Close()
				c = localDownloadClient(t, srv.Listener.Addr().String(), "")
				ca := x509.NewCertPool()
				if mode == "after_tls" {
					ca.AddCert(srv.Certificate())
				}
				c.Transport.(*http.Transport).TLSClientConfig = &tls.Config{RootCAs: ca, ServerName: "127.0.0.1"}
			case "other_host":
				raw = strings.Replace(raw, "quark.cn", "quark.cn.invalid", 1)
				c = localDownloadClient(t, breakHandshake(t, false, nil), "")
			case "https_proxy":
				addr := breakHandshake(t, false, nil)
				c = localDownloadClient(t, addr, "https://"+addr)
			case "cancel":
				c = localDownloadClient(t, breakHandshake(t, false, cancel), "")
			}
			d := New(Options{Client: c}, nil, State{})
			_, err := d.request(ctx, &Source{URL: raw}, 0, 8, 8, true, true)
			shown := Friendly(err)
			if shown == nil || strings.Contains(shown.Error(), "TUN") {
				t.Fatalf("不应判断为夸克下载握手中断：%v", shown)
			}
			switch mode {
			case "after_tls", "other_host":
				if !errors.Is(shown, io.EOF) {
					t.Fatalf("不是预期的普通 EOF：%v", shown)
				}
			case "certificate":
				var cert *tls.CertificateVerificationError
				if !errors.As(shown, &cert) || !strings.Contains(shown.Error(), "证书") {
					t.Fatalf("没有保留证书错误：%v", shown)
				}
			case "https_proxy":
				var ne *NetError
				if !errors.As(shown, &ne) || !ne.Proxy || !strings.Contains(ne.Msg, "代理连不上") {
					t.Fatalf("未识别代理本身的连接错误：%v", shown)
				}
			case "cancel":
				if !errors.Is(shown, context.Canceled) || shown != err {
					t.Fatal("用户取消不应改写为网络故障")
				}
			}
		})
	}
}

// 连接已经建好，正文传了一半才断开。普通续传仍应从写到的位置补齐。
func TestQuarkDownloadTLSResume(t *testing.T) {
	var calls atomic.Int32
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		switch r.Header.Get("Range") {
		case "bytes=0-7":
			w.Header().Set("Content-Range", "bytes 0-7/8")
			w.Header().Set("Content-Length", "8")
			w.WriteHeader(http.StatusPartialContent)
			w.Write([]byte("abcd"))
		case "bytes=4-7":
			w.Header().Set("Content-Range", "bytes 4-7/8")
			w.WriteHeader(http.StatusPartialContent)
			w.Write([]byte("efgh"))
		default:
			w.WriteHeader(http.StatusBadRequest)
		}
	}))
	defer srv.Close()
	c := localDownloadClient(t, srv.Listener.Addr().String(), "")
	ca := x509.NewCertPool()
	ca.AddCert(srv.Certificate())
	c.Transport.(*http.Transport).TLSClientConfig = &tls.Config{RootCAs: ca, ServerName: "127.0.0.1"}
	path := filepath.Join(t.TempDir(), "test.part")
	d := New(Options{Client: c, Path: path, Conns: 1, MaxRetries: 1}, staticSource(testQuarkURL, 8), State{})
	if err := d.Run(context.Background()); err != nil || calls.Load() != 2 || d.Downloaded() != 8 {
		t.Fatalf("传输中断未正常续传：%d 次，%d 字节，%v", calls.Load(), d.Downloaded(), err)
	}
	checkFile(t, path, []byte("abcdefgh"))
}
