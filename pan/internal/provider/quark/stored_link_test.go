package quark

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"path/filepath"
	"strings"
	"testing"

	"pandl/internal/account"
	"pandl/internal/engine"
	"pandl/internal/share"
)

func savedLinkStore(t *testing.T) *account.Store {
	t.Helper()
	store, err := account.Open(filepath.Join(t.TempDir(), "accounts.dat"), nil)
	if err != nil {
		t.Fatal(err)
	}
	if err := store.Put(account.Account{Provider: share.Quark, Cookies: map[string]string{"__pus": "PUS"}}); err != nil {
		t.Fatal(err)
	}
	return store
}

// 有转存回执时，取链异常不能触发重新转存，也不能把登录信息发到不可信地址。
func TestSavedLinkChecksBeforeProbe(t *testing.T) {
	f := newFakeQuark(t)
	store := savedLinkStore(t)
	const link = "https://dl-pc-sz.drive.quark.cn/dl/part?sign=test"
	raw, _ := json.Marshal(taskSource{PwdID: "PWD", FID: "SF1", TempFID: "saved", Size: int64(len(f.content)), Name: "游戏.zip"})
	for _, tc := range []string{"legacy", "normal", "empty", "malformed", "no-url", "foreign", "http", "userinfo",
		"port", "ip", "two-files", "wrong-id", "empty-id", "wrong-size", "conflict", "unrelated", "gone"} {
		t.Run(tc, func(t *testing.T) {
			probes, shares, writes := 0, 0, 0
			response := func(req *http.Request, status int, data any) (*http.Response, error) {
				body, err := json.Marshal(data)
				if err != nil {
					t.Fatal(err)
				}
				return &http.Response{Request: req, StatusCode: status, Body: io.NopCloser(bytes.NewReader(body)), Header: http.Header{}}, nil
			}
			client := &http.Client{Transport: testDirectTransport(func(req *http.Request) (*http.Response, error) {
				if !strings.HasPrefix(req.URL.String(), f.srv.URL+"/") {
					probes++
					if req.URL.String() != link || req.Header.Get("Cookie") == "" || req.Header.Get("Range") != "bytes=0-0" {
						t.Error("发出了不应有的取链探针")
					}
					return response(req, 206, nil)
				}
				if !strings.HasSuffix(req.URL.Path, "/file/download") {
					if req.Method == "POST" && !strings.HasSuffix(req.URL.Path, "/token") {
						writes++
						return nil, io.ErrUnexpectedEOF
					}
					return f.srv.Client().Transport.RoundTrip(req)
				}
				row := map[string]any{"fid": "saved", "size": len(f.content), "download_url": link}
				if isShareRequest(t, req) {
					shares++
					row["fid"], row["file_name"] = "SF1", "游戏.zip"
					return response(req, 200, map[string]any{"status": 200, "data": []any{row}})
				}
				var items any = []any{row}
				switch tc {
				case "legacy":
					items = []any{map[string]any{"download_url": link}}
				case "empty":
					items = []any{}
				case "malformed":
					items = "no-list"
				case "no-url":
					delete(row, "download_url")
				case "foreign":
					row["download_url"] = "https://dl.quark.cn.example.invalid/file"
				case "http":
					row["download_url"] = "http://dl.quark.cn/file"
				case "userinfo":
					row["download_url"] = "https://user@dl.quark.cn/file"
				case "port":
					row["download_url"] = "https://dl.quark.cn:8123/file"
				case "ip":
					row["download_url"] = "https://127.0.0.1/file"
				case "two-files":
					items = []any{row, row}
				case "wrong-id":
					row["fid"] = "someone-else"
				case "empty-id":
					row["fid"] = ""
				case "wrong-size":
					row["size"] = 3
				case "unrelated":
					return response(req, 200, map[string]any{"status": 500, "code": 500, "message": "service not found"})
				case "conflict":
					return response(req, 503, map[string]any{"status": 404, "code": 41011, "message": "file not exist"})
				case "gone":
					return response(req, 200, map[string]any{"status": 404, "code": 41011, "message": "file not exist"})
				}
				return response(req, 200, map[string]any{"status": 200, "data": items})
			})}
			r := NewResolver(client, store)
			var saved json.RawMessage
			ctx := engine.WithSourcePersister(context.Background(), func(data json.RawMessage) error {
				saved = bytes.Clone(data)
				return nil
			})
			src, err := r.Resolve(ctx, raw, true)
			switch tc {
			case "normal", "legacy":
				if err != nil || src == nil || src.URL != link || probes != 1 || shares != 0 {
					t.Fatalf("合规取链失败 %v", err)
				}
			case "gone":
				var ts taskSource
				if err != nil || shares != 1 || probes != 1 || src == nil || json.Unmarshal(src.Persist, &ts) != nil ||
					ts.TempFID != "" || ts.FID != "SF1" || bytes.Contains(src.Persist, []byte("sign=test")) || !bytes.Equal(saved, src.Persist) {
					t.Fatalf("明确找不到临时副本后改为直连，不应再持有旧回执 %v", err)
				}
			default:
				if err == nil || src != nil || shares != 0 || probes != 0 || saved != nil {
					t.Fatalf("异常回包应停止，分享取链 %d，探针 %d，错误 %v", shares, probes, err)
				}
			}
			if writes != 0 {
				t.Fatal("意外修改网盘")
			}
		})
	}
}

func TestShareCredentialsStayInMemory(t *testing.T) {
	f := newFakeQuark(t)
	store := savedLinkStore(t)
	ctx := context.Background()
	s, err := New(f.srv.Client(), store).Open(ctx, share.Link{Provider: share.Quark, ID: "PWD"}, "")
	if err != nil {
		t.Fatal(err)
	}
	list, err := s.List(ctx, "")
	if err != nil || len(list) == 0 {
		t.Fatalf("列表失败：%v", err)
	}
	raw, err := s.TaskSource(list[0])
	if err != nil {
		t.Fatal(err)
	}
	check := func(data json.RawMessage) {
		t.Helper()
		for _, secret := range []string{"shareToken", "SFT1", "STOKEN", "__puus", "https:", "http:"} {
			if bytes.Contains(data, []byte(secret)) {
				t.Error("不应将临时凭据或下载链接写入任务")
				break
			}
		}
	}
	check(raw)
	// 旧任务可能含已经失效的文件令牌。重试使用本次新令牌，转存回执仍需可恢复。
	old := bytes.Replace(raw, []byte("{"), []byte(`{"shareToken":"obsolete",`), 1)
	var saved json.RawMessage
	ctx = engine.WithSourcePersister(ctx, func(data json.RawMessage) error { saved = bytes.Clone(data); return nil })
	src, err := NewResolver(f.srv.Client(), store).Resolve(ctx, old, false)
	if err != nil || src == nil || len(saved) == 0 || !bytes.Equal(saved, src.Persist) {
		t.Fatalf("旧任务转存回执丢失：%v", err)
	}
	check(saved)
}
