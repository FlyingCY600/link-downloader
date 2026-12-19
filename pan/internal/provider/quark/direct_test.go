package quark

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"pandl/internal/account"
	"pandl/internal/share"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
)

// 区分转存前的直连尝试与按转存回执获取地址。后者必须在持久化成功后才允许。
func isShareRequest(t *testing.T, r *http.Request) bool {
	t.Helper()
	data, err := io.ReadAll(r.Body)
	r.Body.Close()
	r.Body = io.NopCloser(bytes.NewReader(data))
	var body struct {
		Share string `json:"pwd_id"`
	}
	if err != nil || json.Unmarshal(data, &body) != nil {
		t.Error("取链请求无法解析")
	}
	return body.Share != ""
}

type testDirectTransport func(*http.Request) (*http.Response, error)

func (fn testDirectTransport) RoundTrip(req *http.Request) (*http.Response, error) { return fn(req) }

// 用假服务同时支持云端转存和直接下载，任何写网盘的尝试都另行计数。
func TestShareDirectNoWrites(t *testing.T) {
	for _, tc := range []string{"normal", "full", "wrong-id", "renamed", "different-size", "foreign-host", "failed-login", "server-error", "rate-limit", "unsupported", "size-limit", "absent-id", "forbidden", "not-found", "conflict", "cancel"} {
		t.Run(tc, func(t *testing.T) {
			f := newFakeQuark(t)
			if tc == "full" {
				f.capacity = 1
			}
			f.files["user"] = driveItem{FID: "user", Name: "游戏.zip"}
			f.parent["user"] = "0"
			store, err := account.Open(filepath.Join(t.TempDir(), "accounts.dat"), nil)
			if err != nil {
				t.Fatal(err)
			}
			if err = store.Put(account.Account{Provider: share.Quark, Cookies: map[string]string{"__pus": "PUS"}}); err != nil {
				t.Fatal(err)
			}
			var direct, mutations, probes, details atomic.Int32
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			transport := f.srv.Client().Transport
			client := &http.Client{Transport: testDirectTransport(func(req *http.Request) (*http.Response, error) {
				if req.URL.Host == "dl-test.quark.cn" {
					probes.Add(1)
					if !strings.Contains(req.Header.Get("Cookie"), "__puus=") || req.Header.Get("Range") != "bytes=0-0" {
						t.Error("未使用当前会话或未核验")
					}
					return &http.Response{Request: req, StatusCode: 206, Body: io.NopCloser(strings.NewReader("a")), Header: http.Header{"X-Oss-Hash-Crc64ecma": []string{"123"}}}, nil
				}
				if req.URL.Scheme != "http" || !strings.HasPrefix(req.URL.String(), f.srv.URL+"/") {
					t.Error("外域收到请求")
					return nil, io.EOF
				}
				p := req.URL.Path
				if strings.HasSuffix(p, "/detail") {
					details.Add(1)
				}
				if strings.HasSuffix(p, "/file/download") {
					data, _ := io.ReadAll(req.Body)
					req.Body.Close()
					req.Body = io.NopCloser(bytes.NewReader(data))
					var body struct {
						Files  []string `json:"fids"`
						Tokens []string `json:"fids_token"`
						Share  string   `json:"pwd_id"`
						Access string   `json:"stoken"`
					}
					if json.Unmarshal(data, &body) != nil {
						t.Error("取链参数无效")
					}
					if body.Share != "" {
						direct.Add(1)
						if body.Share != "PWD" || body.Access != "STOKEN" || len(body.Files) != 1 || body.Files[0] != "SF1" || len(body.Tokens) != 1 || body.Tokens[0] != "SFT1" {
							t.Error("文件或令牌错误")
						}
						row := map[string]any{"fid": "SF1", "size": len(f.content), "file_name": "游戏.zip", "download_url": "https://dl-test.quark.cn/file"}
						status, code := 200, 0
						switch tc {
						case "absent-id":
							row = map[string]any{"download_url": "https://dl-test.quark.cn/file"}
						case "forbidden":
							status, code = 403, 41011
						case "not-found":
							status, code = 404, 41012
						case "size-limit":
							status, code = 400, 23018
						case "wrong-id":
							row["fid"] = "user"
						case "renamed":
							row["file_name"] = "other"
						case "different-size":
							row["size"] = 1
						case "foreign-host":
							row["download_url"] = "https://dl-test.quark.cn.example.invalid/file"
						case "failed-login":
							status, code = 401, 31001
						case "server-error":
							status, code = 503, 500
						case "rate-limit":
							status, code = 429, 429
						case "unsupported", "conflict":
							status, code = 404, 41011
						case "cancel":
							cancel()
							return nil, context.Canceled
						}
						data, _ = json.Marshal(map[string]any{"status": status, "code": code, "data": []any{row}})
						if tc == "conflict" {
							status = 429
						}
						return &http.Response{Request: req, StatusCode: status, Body: io.NopCloser(bytes.NewReader(data)), Header: http.Header{}}, nil
					}
				} else if req.Method == "POST" && !strings.HasSuffix(p, "/token") {
					mutations.Add(1)
				}
				return transport.RoundTrip(req)
			})}
			r := NewResolver(client, store)
			raw, _ := json.Marshal(taskSource{PwdID: "PWD", FID: "SF1", PdirFID: "0", ShareToken: "stale", Name: "游戏.zip", Size: int64(len(f.content))})
			src, err := r.Resolve(ctx, raw, false)
			if direct.Load() != 1 || details.Load() != 1 {
				t.Fatalf("应按当前分享先试直连一次，实际直连 %d，查页 %d，写网盘 %d", direct.Load(), details.Load(), mutations.Load())
			}
			switch tc {
			case "normal", "full":
				if err != nil || src == nil || src.Verify == nil || src.VerifyName != "CRC64" || len(src.Persist) != 0 || probes.Load() != 1 {
					t.Fatalf("直连或校验异常 %v", err)
				}
				if src.MaxChunk <= 0 || src.MaxChunk > 64<<20 {
					t.Fatalf("直下未限制单次读取的范围：%d", src.MaxChunk)
				}
				if e := r.Finish(ctx, raw); e != nil {
					t.Fatal(e)
				}
				if _, e := r.Resolve(ctx, raw, true); e != nil || direct.Load() != 2 {
					t.Fatal("刷新未再次核对分享")
				}
			case "unsupported", "size-limit":
				if err != nil || src == nil || len(src.Persist) == 0 || f.saves != 1 {
					t.Fatalf("不支持直连时转存异常 %v", err)
				}
				if src.MaxChunk <= 0 || src.MaxChunk > 64<<20 {
					t.Fatalf("转存回执取链未限制单次读取的范围：%d", src.MaxChunk)
				}
				if _, err := r.Resolve(ctx, src.Persist, true); err != nil || direct.Load() != 1 || f.saves != 1 {
					t.Fatal("应复用已有回执")
				}
				if e := r.Finish(ctx, src.Persist); e != nil {
					t.Fatal(e)
				}
			default:
				if err == nil || probes.Load() != 0 {
					t.Fatal("异常响应必须停下")
				}
				if tc == "failed-login" && !account.NeedsLogin(err) {
					t.Fatal("登录失效未提示")
				}
			}
			if tc != "unsupported" && tc != "size-limit" && (mutations.Load() != 0 || f.saves != 0 || len(f.deleted) > 0 || r.StagedBytes() != 0) {
				t.Fatal("直连或出错不应改用户网盘")
			}
			if f.files["user"].Name != "游戏.zip" || f.parent["user"] != "0" {
				t.Fatal("误改用户文件")
			}
		})
	}
}

func TestDirectSelectionSpaceNote(t *testing.T) {
	f := newFakeQuark(t)
	store, _ := account.Open(filepath.Join(t.TempDir(), "accounts.dat"), nil)
	_ = store.Put(account.Account{Provider: share.Quark, Cookies: map[string]string{"__pus": "PUS"}})
	s := &session{p: New(f.srv.Client(), store)}
	st, err := s.Stage(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	note, warn := st.Note([]int64{f.capacity + 1}, 0)
	if warn || strings.Contains(note, "下不了") || !strings.Contains(note, "直接下载") {
		t.Fatalf("支持直连的分享不能提前判空间不足：%s", note)
	}
}
