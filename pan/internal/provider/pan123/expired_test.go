package pan123

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"

	"pandl/internal/account"
	"pandl/internal/engine"
	"pandl/internal/share"
)

// 登录失效以后，分享照样打得开，但取下载地址、列文件、转存、删文件给的都是 20101「未登录」，不是 401
// （2026-12-12 在两个真的失效了的账号上看到的；以前没认出来，设置里一直写着「已登录」）。
func TestExpiredLogin(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("/b/api/share/get", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, map[string]any{"code": 0, "data": map[string]any{"Next": "-1", "InfoList": []map[string]any{
			{"FileId": 99, "FileName": "资料.zip", "Type": 0, "Size": 5, "Etag": strings.Repeat("a", 32), "S3KeyFlag": "1-0"},
		}}})
	})
	mux.HandleFunc("/b/api/user/info", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, map[string]any{"code": 401, "message": "token is invalid"})
	})
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, map[string]any{"code": 20101, "message": "未登录"})
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	apiBase = srv.URL + "/b/api"
	ctx := context.Background()
	store, err := account.Open(filepath.Join(t.TempDir(), "acc.dat"), nil)
	if err != nil {
		t.Fatal(err)
	}
	old := account.Account{Provider: share.Pan123, UID: "1", Token: "OLD"}
	if err := store.Put(old); err != nil {
		t.Fatal(err)
	}
	sess, err := New(srv.Client(), store).Open(ctx, share.Link{Provider: share.Pan123, ID: "KEY"}, "")
	if err != nil {
		t.Fatal(err)
	}
	if note := sess.DownloadNote(); note != "" {
		t.Fatalf("还不知道失效了，不该提示：%s", note)
	}
	entries, _ := sess.List(ctx, "")
	raw, err := sess.TaskSource(entries[0])
	if err != nil {
		t.Fatal(err)
	}
	r := NewResolver(srv.Client(), store)
	bad := func(what string, err error) {
		t.Helper()
		if !errors.Is(err, account.ErrExpired) || !account.NeedsLogin(err) || !engine.IsPermanent(err) || !strings.Contains(err.Error(), "123云盘登录已失效") {
			t.Errorf("%s：应该说登录已失效，而且不自动重试：%v", what, err)
		}
	}
	_, err = r.Resolve(ctx, raw, false)
	bad("取下载地址", err)
	_, err = r.listDir(ctx, "OLD", 0)
	bad("列文件", err)
	_, err = r.copySave(ctx, "OLD", taskSource{}, 7, 0)
	bad("转存", err)
	bad("查转存进度", r.waitSave(ctx, "OLD", "1"))
	bad("删临时文件", r.trash(ctx, "OLD", nil))
	if err := r.Sweep(ctx, []json.RawMessage{}); err != nil {
		t.Errorf("没有本任务回执，启动不应访问网盘：%v", err)
	}
	if _, err := NewLoginer(srv.Client()).Check(ctx, old); !errors.Is(err, account.ErrExpired) {
		t.Errorf("检查登录：%v", err)
	}

	store.SetExpired(old)
	if note := sess.DownloadNote(); !strings.Contains(note, "失效") {
		t.Errorf("知道失效以后，分享卡片上要说：%q", note)
	}
	_ = store.Put(account.Account{Provider: share.Pan123, UID: "1", Token: "NEW"})
	if note := sess.DownloadNote(); note != "" {
		t.Errorf("重新登录以后不该再提示：%s", note)
	}
	_ = store.Delete(share.Pan123)
	_, err = r.Resolve(ctx, raw, false)
	if err == nil || !account.NeedsLogin(err) || errors.Is(err, account.ErrExpired) {
		t.Errorf("没登录：界面要给登录按钮，但不是「失效」：%v", err)
	}
}
