package pikpak

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"pandl/internal/account"
	"pandl/internal/engine"
	"pandl/internal/share"
)

// cloud 在假的 PikPak 上加了授权服务器和一个人的网盘。
type cloud struct {
	*fake
	t     *testing.T
	store *account.Store
	p     *Provider

	mu      sync.Mutex
	n       int
	access  string // 现在有效的访问令牌
	refresh string // 现在有效的换令牌用的那张（用一次就换）
	life    int    // 访问令牌多少秒到期
	renews  int
	vip     map[string]any

	// 授权
	registers []map[string]any
	noDevice  bool              // 不给短码
	codes     map[string]string // 授权码 → code_challenge
	device    string            // 短码的状态：authorization_pending / slow_down / access_denied / ok
	asks      int
	scope     any

	// 网盘
	files    map[string]map[string]any
	tasks    []map[string]any
	limit    int64
	used     int64
	trash    int64
	restores [][]string
	trashed  []string
	deny     func(ids []string) (status int, kind string) // 转存时先问它
	lose     bool                                         // 转存做了，但回答在路上丢了
	slow     int                                          // 转存任务要问几次才做完
	failTask string                                       // 转存任务没做成的原因
	flaky    int                                          // 接下来几次查任务时说服务器忙
}

func newCloud(t *testing.T, loggedIn bool) *cloud {
	store, err := account.Open(filepath.Join(t.TempDir(), "accounts"), nil)
	if err != nil {
		t.Fatal(err)
	}
	c := &cloud{fake: newFake(t), t: t, store: store, p: New(&http.Client{}, store), life: 7200, codes: map[string]string{},
		device: "authorization_pending", scope: "openid files:manage account", files: map[string]map[string]any{}, limit: 6 << 30,
		vip: map[string]any{"status": "invalid", "type": "novip", "expire": ""}}
	oldE, oldM := pollEvery, pollMax
	pollEvery, pollMax = time.Millisecond, 2*time.Second
	t.Cleanup(func() { pollEvery, pollMax = oldE, oldM })
	c.bearer = c.auth
	if loggedIn {
		c.login()
	}
	c.signIn()
	c.drive()
	return c
}

// login 直接放一个登录好的账号。
func (c *cloud) login() {
	c.issue()
	t := tokens{Access: c.access, Refresh: c.refresh, Expires: int64(c.life)}
	_ = c.store.Put(t.put(account.Account{Provider: share.PikPak, UID: "me", Nickname: "小明"}, app{id: "app1", secret: "s1"}))
}

// issue 发一套新的令牌（调用时要拿着锁，或者还没开始用）。
func (c *cloud) issue() map[string]any {
	c.n++
	c.access, c.refresh = fmt.Sprintf("access%d", c.n), fmt.Sprintf("refresh%d", c.n)
	return map[string]any{"token_type": "Bearer", "access_token": c.access, "refresh_token": c.refresh, "expires_in": c.life, "scope": c.scope}
}

func (c *cloud) auth(w http.ResponseWriter, r *http.Request) bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.access != "" && r.Header.Get("Authorization") == "Bearer "+c.access {
		if r.Header.Get("X-Captcha-Token")+r.Header.Get("X-Client-ID") != "" || strings.Contains(r.UserAgent(), "Chrome") {
			c.t.Errorf("登录以后还在用网页版的身份：%v", r.Header)
		}
		return true
	}
	refuse(w, 401, "unauthenticated")
	return false
}

func refuse(w http.ResponseWriter, code int, kind string) {
	say(w, code, map[string]any{"error": kind, "error_code": 3, "error_description": "desc of " + kind})
}

// put 往网盘里放一个文件。
func (c *cloud) put(id, parent, name string, created time.Time, params map[string]any) {
	at := created.Format(time.RFC3339)
	c.files[id] = map[string]any{"kind": "drive#file", "id": id, "parent_id": parent, "name": name, "size": fmt.Sprint(len(c.blob)), "hash": c.hash,
		"phase": "PHASE_TYPE_COMPLETE", "trashed": false, "created_time": at, "modified_time": at,
		"params": params, "audit": map[string]any{"status": "STATUS_OK"},
		"links": map[string]any{"application/octet-stream": map[string]any{"url": c.srv.URL + "/own/" + id}}}
}

func (c *cloud) folder(id, parent, name string) {
	c.files[id] = map[string]any{"kind": "drive#folder", "id": id, "parent_id": parent, "name": name, "trashed": false,
		"created_time": time.Now().AddDate(-1, 0, 0).Format(time.RFC3339)}
}

// signIn 是授权服务器的接口。
func (c *cloud) signIn() {
	c.mux.HandleFunc("POST /v1/clients-registrations/openid-connect", func(w http.ResponseWriter, r *http.Request) {
		var b map[string]any
		_ = json.NewDecoder(r.Body).Decode(&b)
		c.mu.Lock()
		defer c.mu.Unlock()
		if c.noDevice && strings.Contains(fmt.Sprint(b["grant_types"]), "device_code") {
			refuse(w, 400, "invalid_client_metadata")
			return
		}
		c.registers = append(c.registers, b)
		n := len(c.registers)
		say(w, 200, map[string]any{"client_id": fmt.Sprintf("app%d", n), "client_secret": fmt.Sprintf("s%d", n)})
	})
	c.mux.HandleFunc("POST /v1/auth/device/code", func(w http.ResponseWriter, r *http.Request) {
		_ = r.ParseForm()
		if c.noDevice {
			refuse(w, 400, "unauthorized_client")
			return
		}
		say(w, 200, map[string]any{"device_code": "dev-" + r.Form.Get("client_id"), "user_code": "ABCD",
			"verification_uri":          "https://mypikpak.com/drive/activate",
			"verification_uri_complete": "https://mypikpak.com/drive/activate?user_code=ABCD", "expires_in": 600, "interval": 1})
	})
	c.mux.HandleFunc("POST /v1/auth/token", func(w http.ResponseWriter, r *http.Request) {
		_ = r.ParseForm()
		f := r.Form
		c.mu.Lock()
		defer c.mu.Unlock()
		if f.Get("client_id") == "" || f.Get("client_secret") != "s"+strings.TrimPrefix(f.Get("client_id"), "app") {
			refuse(w, 401, "invalid_client")
			return
		}
		switch f.Get("grant_type") {
		case "refresh_token":
			c.renews++
			if f.Get("refresh_token") != c.refresh {
				refuse(w, 400, "invalid_grant")
				return
			}
			time.Sleep(20 * time.Millisecond)
		case "authorization_code":
			sum := sha256.Sum256([]byte(f.Get("code_verifier")))
			want, ok := c.codes[f.Get("code")]
			delete(c.codes, f.Get("code"))
			if !ok || want != base64.RawURLEncoding.EncodeToString(sum[:]) || !strings.HasSuffix(f.Get("redirect_uri"), "/callback") {
				refuse(w, 400, "invalid_grant")
				return
			}
		case deviceGrant:
			c.asks++
			if c.device != "ok" || !strings.HasPrefix(f.Get("device_code"), "dev-app") {
				refuse(w, 400, c.device)
				return
			}
		default:
			refuse(w, 400, "unsupported_grant_type")
			return
		}
		say(w, 200, c.issue())
	})
	c.mux.HandleFunc("GET /v1/user/me", func(w http.ResponseWriter, r *http.Request) {
		if c.auth(w, r) {
			say(w, 200, map[string]any{"sub": "me", "name": "", "email": "somebody@example.com"})
		}
	})
	c.mux.HandleFunc("GET /drive/v1/privilege/vip", func(w http.ResponseWriter, r *http.Request) {
		if c.auth(w, r) {
			say(w, 200, map[string]any{"data": c.vip})
		}
	})
}

// handle 登记一个要登录的接口，调用时拿着锁。
func (c *cloud) handle(pattern string, f http.HandlerFunc) {
	c.mux.HandleFunc(pattern, func(w http.ResponseWriter, r *http.Request) {
		if c.auth(w, r) {
			c.mu.Lock()
			defer c.mu.Unlock()
			f(w, r)
		}
	})
}

// settle 等假网盘手上的请求做完。回答丢了（lose）的时候，测试这边先看到断线，那边可能还没收尾。
func (c *cloud) settle() { c.mu.Lock(); defer c.mu.Unlock() }

// drive 是网盘的接口。
func (c *cloud) drive() {
	c.handle("GET /drive/v1/about", func(w http.ResponseWriter, _ *http.Request) {
		say(w, 200, map[string]any{"quota": map[string]any{"limit": fmt.Sprint(c.limit), "usage": fmt.Sprint(c.used), "usage_in_trash": fmt.Sprint(c.trash)}})
	})
	c.handle("POST /drive/v1/share/restore", c.restore)
	c.handle("GET /drive/v1/tasks", func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Query().Get("type") != "restore" {
			c.t.Error("查任务时没有写类型")
		}
		all := slices.Clone(c.tasks)
		slices.Reverse(all)
		say(w, 200, map[string]any{"tasks": all})
	})
	c.handle("GET /drive/v1/tasks/{id}", func(w http.ResponseWriter, r *http.Request) {
		if c.flaky > 0 {
			c.flaky--
			refuse(w, 503, "unavailable")
			return
		}
		for _, t := range c.tasks {
			if t["id"] != r.PathValue("id") {
				continue
			}
			if c.slow > 0 {
				c.slow--
				say(w, 200, map[string]any{"id": t["id"], "phase": "PHASE_TYPE_RUNNING", "params": map[string]any{"trace_file_ids": t["ids"]}})
				return
			}
			say(w, 200, t)
			return
		}
		refuse(w, 404, "task_not_found")
	})
	c.handle("GET /drive/v1/files", func(w http.ResponseWriter, r *http.Request) { // 一页两个
		q := r.URL.Query()
		if !strings.Contains(q.Get("filters"), `"trashed":{"eq":false}`) {
			c.t.Error("列文件时没有排除回收站")
		}
		ids := []string{}
		for id, f := range c.files {
			if f["parent_id"] == q.Get("parent_id") && f["trashed"] == false && (!strings.Contains(q.Get("filters"), "folder") || f["kind"] == "drive#folder") {
				ids = append(ids, id)
			}
		}
		slices.Sort(ids)
		from, next := 0, ""
		_, _ = fmt.Sscanf(q.Get("page_token"), "%d", &from)
		out := []any{}
		for i := from; i < min(from+2, len(ids)); i++ {
			out = append(out, c.files[ids[i]])
		}
		if from+2 < len(ids) {
			next = fmt.Sprint(from + 2)
		}
		say(w, 200, map[string]any{"files": out, "next_page_token": next})
	})
	c.handle("POST /drive/v1/files", func(w http.ResponseWriter, r *http.Request) {
		var b map[string]string
		_ = json.NewDecoder(r.Body).Decode(&b)
		c.n++
		id := fmt.Sprintf("folder%d", c.n)
		c.folder(id, b["parent_id"], b["name"])
		say(w, 200, map[string]any{"file": c.files[id]})
	})
	c.handle("GET /drive/v1/files/{id}", func(w http.ResponseWriter, r *http.Request) {
		f, ok := c.files[r.PathValue("id")]
		if !ok {
			refuse(w, 404, "file_not_found")
			return
		}
		if r.URL.Query().Get("usage") != "FETCH" {
			c.t.Error("取下载地址时没有写用途")
		}
		say(w, 200, f)
	})
	batch := func(do func(f map[string]any, id, to string)) http.HandlerFunc {
		return func(w http.ResponseWriter, r *http.Request) {
			var b struct {
				IDs []string          `json:"ids"`
				To  map[string]string `json:"to"`
			}
			_ = json.NewDecoder(r.Body).Decode(&b)
			to := b.To["parent_id"]
			if b.To != nil && c.files[to] == nil {
				refuse(w, 404, "file_not_found")
				return
			}
			for _, id := range b.IDs {
				if c.files[id] == nil {
					refuse(w, 404, "file_not_found")
					return
				}
				do(c.files[id], id, to)
			}
			say(w, 200, map[string]any{"task_id": "x"})
		}
	}
	c.handle("POST /drive/v1/files:batchMove", batch(func(f map[string]any, _, to string) { f["parent_id"] = to }))
	c.handle("POST /drive/v1/files:batchTrash", batch(func(f map[string]any, id, _ string) {
		f["trashed"] = true
		c.trash += int64(len(c.blob))
		c.trashed = append(c.trashed, id)
	}))
	c.handle("POST /drive/v1/files:batchDelete", func(http.ResponseWriter, *http.Request) {
		c.t.Error("授权页上只写了「删除到回收站」，不能彻底删")
	})
	c.mux.HandleFunc("/own/{id}", func(w http.ResponseWriter, r *http.Request) {
		http.ServeContent(w, r, "", time.Time{}, bytes.NewReader(c.blob))
	})
}

// restore 转存：任务做完后 trace_file_ids 里是「原来的 ID → 新的 ID」。
func (c *cloud) restore(w http.ResponseWriter, r *http.Request) {
	var b struct {
		Share  string            `json:"share_id"`
		Pass   string            `json:"pass_code_token"`
		Files  []string          `json:"file_ids"`
		Params map[string]string `json:"params"`
	}
	_ = json.NewDecoder(r.Body).Decode(&b)
	if b.Share != "VPshare" || !c.passTokens[b.Pass] || b.Params["trace_file_ids"] != strings.Join(b.Files, ",") {
		c.t.Errorf("转存的请求不对：%+v", b)
	}
	c.restores = append(c.restores, b.Files)
	if c.deny != nil {
		if code, kind := c.deny(b.Files); kind != "" {
			refuse(w, code, kind)
			return
		}
	}
	now := time.Now()
	task := map[string]any{"id": fmt.Sprintf("task%d", len(c.restores)), "type": "restore", "phase": "PHASE_TYPE_COMPLETE",
		"ids": strings.Join(b.Files, ","), "created_time": now.Format(time.RFC3339)}
	if c.failTask != "" {
		task["phase"], task["message"], task["params"] = "PHASE_TYPE_ERROR", "没存成", map[string]any{"error_detail": c.failTask, "trace_file_ids": ""}
		c.failTask = ""
	} else {
		m := map[string]string{}
		for _, id := range b.Files {
			m[id] = fmt.Sprintf("copy%d-%s", len(c.restores), id)
			c.put(m[id], "default", id+"(1).mkv", now, map[string]any{"original_file_id": id, "original_share_id": b.Share})
			c.used += int64(len(c.blob))
		}
		raw, _ := json.Marshal(m)
		task["params"] = map[string]any{"trace_file_ids": string(raw)}
	}
	c.tasks = append(c.tasks, task)
	if c.lose {
		c.lose = false
		if conn, _, err := w.(http.Hijacker).Hijack(); err == nil {
			_ = conn.Close()
		}
		return
	}
	say(w, 200, map[string]any{"share_status": "OK", "restore_status": "RESTORE_START", "file_id": "default", "restore_task_id": task["id"]})
}

// kept 是任务里保存的信息：和队列一样，转存过程中随时更新。
type kept struct{ raw json.RawMessage }

func (k *kept) ctx() context.Context {
	return engine.WithSourcePersister(context.Background(), func(raw json.RawMessage) error { k.raw = raw; return nil })
}

func (k *kept) source() taskSource {
	var ts taskSource
	_ = json.Unmarshal(k.raw, &ts)
	return ts
}

func (c *cloud) task(file string) *kept {
	raw, _ := json.Marshal(taskSource{Share: "VPshare", Pwd: pass, File: file, Name: file + ".mkv", Size: int64(len(c.blob)), LocalID: "task-" + file})
	return &kept{raw}
}

func (c *cloud) resolve(r *Resolver, k *kept) *engine.Source {
	c.t.Helper()
	src, err := r.Resolve(k.ctx(), k.raw, false)
	if err != nil {
		c.t.Fatal(err)
	}
	if !strings.HasPrefix(src.URL, "https://") {
		c.t.Fatalf("下载地址没有换成 https：%s", src.URL)
	}
	src.URL = "http" + strings.TrimPrefix(src.URL, "https") // 假服务器只有 http
	return src
}

// download 按来源把文件下下来核对。
func (c *cloud) download(src *engine.Source) {
	c.t.Helper()
	resp, err := http.Get(src.URL) //nolint:noctx // 测试
	if err != nil {
		c.t.Fatal(err)
	}
	defer resp.Body.Close()
	got, _ := io.ReadAll(resp.Body)
	if !bytes.Equal(got, c.blob) || src.Size != int64(len(c.blob)) || src.VerifyName != "GCID" {
		c.t.Fatalf("下到的内容不对（%d 字节）：%+v", len(got), src)
	}
}

// browser 打开授权页（检查里面的参数），点「授权」以后跳回本机；返回本机页面上的字。change 可以改跳回来时带的参数。
func (c *cloud) browser(page string, change func(url.Values)) (int, string) {
	c.t.Helper()
	u, err := url.Parse(page)
	if err != nil {
		c.t.Fatal(err)
	}
	q := u.Query()
	if !strings.HasPrefix(page, authPage+"?") || q.Get("scope") != authScope || q.Get("response_type") != "code" || q.Get("code_challenge_method") != "S256" ||
		!strings.HasPrefix(q.Get("client_id"), "app") || len(q.Get("state")) < 20 {
		c.t.Fatalf("授权页的参数不对：%s", page)
	}
	c.mu.Lock()
	c.n++
	code := fmt.Sprintf("code%d", c.n)
	c.codes[code] = q.Get("code_challenge")
	c.mu.Unlock()
	back := url.Values{"code": {code}, "state": {q.Get("state")}, "scope": {"openid"}}
	if change != nil {
		change(back)
	}
	resp, err := http.Get(q.Get("redirect_uri") + "?" + back.Encode()) //nolint:noctx // 测试
	if err != nil {
		c.t.Fatal(err)
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, string(body)
}
