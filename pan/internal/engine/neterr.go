package engine

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptrace"
	"net/url"
	"os"
	"runtime"
	"strings"
	"sync/atomic"
	"syscall"
)

// ---------------------------------------------------------------- 国外的网盘

// abroadSites 是国内要走代理才能连上的网盘。界面把「设置里填的代理，没填就是 Windows 的系统代理」传进来
// （SetAbroadProxy），只给这些网站用，改了马上生效。
// 百度、夸克、123云盘不跟随系统代理：绕一圈代理反而慢，它们只认设置里自己填的代理。
var abroadSites = []struct {
	name  string
	hosts []string
}{
	{"Mega", []string{"mega.nz", "mega.co.nz", "mega.io"}},
	{"PikPak", []string{"mypikpak.com", "mypikpak.net"}},
}

// abroadSite 返回网站的名字；不是国外网盘的返回空。
func abroadSite(host string) string {
	host = strings.ToLower(host)
	for _, s := range abroadSites {
		for _, h := range s.hosts {
			if host == h || strings.HasSuffix(host, "."+h) {
				return s.name
			}
		}
	}
	return ""
}

type proxyURL struct{ u *url.URL } // u 为 nil = 直连

// abroadProxy 是国外网盘用的代理；没设过（nil）时和别的网站一样。
var abroadProxy atomic.Pointer[proxyURL]

// SetAbroadProxy 设置连接国外网盘用的代理（http://、socks5:// 或 主机:端口，空表示直连）。
func SetAbroadProxy(p string) error {
	if p = strings.TrimSpace(p); p == "" {
		abroadProxy.Store(&proxyURL{})
		return nil
	}
	u, err := parseProxy(p)
	if err != nil {
		return err
	}
	abroadProxy.Store(&proxyURL{u})
	return nil
}

// AbroadProxy 返回国外网盘用的代理，给 BT 连公开 Tracker 用；没设过就直连。
func AbroadProxy(*http.Request) (*url.URL, error) {
	if p := abroadProxy.Load(); p != nil {
		return p.u, nil
	}
	return nil, nil
}

func parseProxy(p string) (*url.URL, error) {
	if !strings.Contains(p, "://") {
		p = "http://" + p
	}
	u, err := url.Parse(p)
	if err != nil {
		return nil, fmt.Errorf("代理地址格式不对：%w", err)
	}
	return u, nil
}

// proxyFor 返回每个请求该走哪个代理：国外网盘用 SetAbroadProxy 设的；其它的用 proxy，空表示用环境变量里的。
func proxyFor(proxy string) (func(*http.Request) (*url.URL, error), error) {
	base := http.ProxyFromEnvironment
	if p := strings.TrimSpace(proxy); p != "" {
		u, err := parseProxy(p)
		if err != nil {
			return nil, err
		}
		base = http.ProxyURL(u)
	}
	return func(r *http.Request) (*url.URL, error) {
		if p := abroadProxy.Load(); p != nil && abroadSite(r.URL.Hostname()) != "" {
			return p.u, nil
		}
		return base(r)
	}, nil
}

// ---------------------------------------------------------------- 网络错误 → 看得懂的话

// NetError 是连不上网站的错误：Error 给用户看，原来的错误在 Err 里。
type NetError struct {
	Proxy bool
	Msg   string
	Err   error
}

func (e *NetError) Error() string { return e.Msg }
func (e *NetError) Unwrap() error { return e.Err }

// 仅在夸克下载请求本身确实断在 TLS 握手时提示排查分流。响应中断同样可能返回 EOF，
// 已拿到过连接（包括重定向）、代理本身连接失败或没有握手证据时仍走原来的错误提示。
func doDownloadRequest(client *http.Client, req *http.Request) (*http.Response, error) {
	host := strings.ToLower(req.URL.Hostname())
	if req.URL.Scheme != "https" || (host != "drive.quark.cn" && !strings.HasSuffix(host, ".drive.quark.cn")) {
		return client.Do(req)
	}
	// 连接池可能先交付一条已有连接，另一个拨号的回调稍后才到。
	var gotConn atomic.Bool
	var interrupted atomic.Pointer[error]
	trace := &httptrace.ClientTrace{
		GotConn: func(httptrace.GotConnInfo) { gotConn.Store(true) },
		TLSHandshakeDone: func(_ tls.ConnectionState, err error) {
			if errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) || errors.Is(err, syscall.ECONNRESET) ||
				(runtime.GOOS == "windows" && errors.Is(err, syscall.Errno(10054))) { // WSAECONNRESET
				interrupted.Store(&err)
			}
		},
	}
	resp, err := client.Do(req.WithContext(httptrace.WithClientTrace(req.Context(), trace)))
	failure := interrupted.Load()
	if err == nil || failure == nil || gotConn.Load() || req.Context().Err() != nil || !errors.Is(err, *failure) {
		return resp, err
	}
	var op *net.OpError
	if errors.As(err, &op) && op.Op == "proxyconnect" {
		return resp, err
	}
	return resp, &NetError{Msg: "连接夸克下载服务器时，TLS 握手中断。如果使用代理或 TUN，请检查夸克下载域名的分流规则后重试", Err: err}
}

// DiskWriteError 把本地写入失败和网络错误、网盘配额用尽分开。
type DiskWriteError struct {
	error
	Full bool
}

func (e *DiskWriteError) Unwrap() error { return e.error }

// WriteError 本地文件系统的错误不消耗网络重试次数。保留原始错误以便定位。
func WriteError(err error) error {
	msg := "写入磁盘失败，请检查保存位置和磁盘连接"
	full := false
	switch {
	case errors.Is(err, syscall.ENOSPC) || runtime.GOOS == "windows" && (errors.Is(err, syscall.Errno(112)) || errors.Is(err, syscall.Errno(39))):
		msg = "磁盘空间不足"
		full = true
	case errors.Is(err, syscall.EFBIG) || runtime.GOOS == "windows" && errors.Is(err, syscall.Errno(223)):
		msg = "文件太大，超出磁盘支持的大小"
	}
	return Permanent(&DiskWriteError{fmt.Errorf("%s：%w", msg, err), full})
}

// Friendly 把 Go 的网络错误（Get "https://…": dial tcp …）换成看得懂的话；不是网络错误的原样返回。
func Friendly(err error) error {
	var pathErr *os.PathError
	if errors.As(err, &pathErr) && (pathErr.Op == "truncate" || pathErr.Op == "write" || pathErr.Op == "sync") {
		return WriteError(pathErr)
	}
	var ne *NetError
	var ue *url.Error
	if err == nil || errors.As(err, &ne) || !errors.As(err, &ue) || errors.Is(err, context.Canceled) {
		return err
	}
	host := ""
	if u, perr := url.Parse(ue.URL); perr == nil {
		host = u.Hostname()
	}
	var op *net.OpError
	if errors.As(err, &op) && op.Op == "proxyconnect" {
		return &NetError{Proxy: true, Msg: "代理连不上，请确认代理软件已经打开、代理地址没填错", Err: err}
	}
	if site := abroadSite(host); site != "" {
		return &NetError{Proxy: true, Msg: "连不上 " + site + "：这个网站在国内要开代理（VPN）才能用，请确认代理已打开、节点能用后重试", Err: err}
	}
	var cert *tls.CertificateVerificationError
	var ca x509.UnknownAuthorityError
	var dns *net.DNSError
	var to net.Error
	switch {
	case errors.As(err, &cert), errors.As(err, &ca):
		return &NetError{Proxy: true, Msg: "连接 " + host + " 时证书不对，可能被代理或杀毒软件拦截了，请关掉它们后重试", Err: err}
	case errors.As(err, &dns):
		return &NetError{Proxy: false, Msg: "网络不通（找不到 " + host + "），请检查网络后重试", Err: err}
	case errors.As(err, &to) && to.Timeout():
		return &NetError{Proxy: false, Msg: "连接 " + host + " 超时，请检查网络后重试", Err: err}
	}
	return &NetError{Proxy: false, Msg: "连接 " + host + " 出错，请检查网络后重试（" + root(ue.Err).Error() + "）", Err: err}
}

// root 返回最里面的那个错误（外面几层是网址、端口这些，不用给用户看）。
func root(err error) error {
	for {
		in := errors.Unwrap(err)
		if in == nil {
			return err
		}
		err = in
	}
}
