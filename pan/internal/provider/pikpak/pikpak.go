package pikpak

import (
	"context"
	"crypto/rand"
	"crypto/sha1"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"

	"pandl/internal/account"
	"pandl/internal/engine"
	"pandl/internal/provider/staging"
	"pandl/internal/share"
)

const pwdLabel = "密码"

// maxConns：PikPak 的下载服务器一条地址最多 8 个连接，再多就回 503（官方命令行工具的说明里写的）。
const maxConns = 8

const loginHow = "。登录 PikPak 就能下完整的：会先转存到你的 PikPak 网盘，再下载"

// errNeedLogin：这个文件 PikPak 不给没登录的人下载地址。
var errNeedLogin = errors.New("PikPak 不给没登录的人下这个文件（只给图片、音频和两分钟以内的视频）" + loginHow)

// partError：PikPak 只给没登录的人这个视频的前面一部分。
func partError(got, size int64) error {
	if got <= 0 {
		return errors.New("PikPak 不给没登录的人下这个视频" + loginHow)
	}
	return fmt.Errorf("PikPak 只给没登录的人这个视频的前 %d%%%s", min(got*100/size, 99), loginHow)
}

// num 是接口里的数字（有的写成 "123"，有的写成 123）。
type num int64

func (n *num) UnmarshalJSON(b []byte) error {
	s := strings.Trim(string(b), `"`)
	if s == "" || s == "null" {
		*n = 0
		return nil
	}
	v, err := strconv.ParseInt(s, 10, 64)
	*n = num(v)
	return err
}

type media struct {
	IsOrigin bool `json:"is_origin"`
	Link     struct {
		URL string `json:"url"`
	} `json:"link"`
}

type file struct {
	ID       string  `json:"id"`
	Kind     string  `json:"kind"` // drive#file / drive#folder
	Name     string  `json:"name"`
	Mime     string  `json:"mime_type"`
	Size     num     `json:"size"`
	Hash     string  `json:"hash"`
	Modified string  `json:"user_modified_time"`
	Created  string  `json:"created_time"`
	Content  string  `json:"web_content_link"`
	Medias   []media `json:"medias"`
	Audit    struct {
		Status  string `json:"status"`
		Message string `json:"message"`
	} `json:"audit"`
	Params json.RawMessage `json:"params"`
}

func (f *file) isDir() bool { return f.Kind == "drive#folder" }

// link 返回原文件的下载地址；没登录时只有图片、音频（Content）和视频（网页播放器「Original」那一档，就是原文件）有。
func (f *file) link() string {
	if f.Content != "" {
		return f.Content
	}
	for _, m := range f.Medias {
		if m.IsOrigin && m.Link.URL != "" {
			return m.Link.URL
		}
	}
	return ""
}

// anonymous 返回没登录的人能看这个视频的前多少（1 是全部）。PikPak 自己写在 params 里，两分钟以内的视频都是 "1.00"。
func (f *file) anonymous() float64 {
	var p struct {
		Range string `json:"anonymous_play_range"`
	}
	if json.Unmarshal(f.Params, &p) != nil {
		return 1
	}
	v, err := strconv.ParseFloat(p.Range, 64)
	if err != nil || v < 0 || v > 1 {
		return 1
	}
	return v
}

type status struct {
	Status string `json:"share_status"`
	Text   string `json:"share_status_text"`
}

// err 把分享的状态换成错误；正常返回 nil。
func (s status) err() error {
	switch s.Status {
	case "OK", "":
		return nil
	case "PASS_CODE_EMPTY":
		return &share.PasswordError{Label: pwdLabel}
	case "PASS_CODE_ERROR":
		return &share.PasswordError{Label: pwdLabel, Wrong: true}
	case "NOT_FOUND", "DELETED", "EXPIRED":
		return share.ErrNotFound
	}
	if strings.Contains(s.Status, "SENSITIVE") {
		return errors.New("这个分享被 PikPak 判定为违规内容，已经被屏蔽")
	}
	if s.Text == "" {
		return errors.New("PikPak：分享打不开（" + s.Status + "）")
	}
	return fmt.Errorf("PikPak：%s（%s）", s.Text, s.Status)
}

// opened 是打开过的分享：后面列文件、查文件都要带上 PassToken。
type opened struct {
	status
	Title     string `json:"title"`
	PassToken string `json:"pass_code_token"`
}

func (c *client) open(ctx context.Context, id, pwd string) (opened, error) {
	var o opened
	q := url.Values{"share_id": {id}, "pass_code": {pwd}, "limit": {"1"}, "thumbnail_size": {"SIZE_SMALL"}}
	if err := c.get(ctx, "/drive/v1/share", q, &o); err != nil {
		return o, err
	}
	err := o.err()
	var pe *share.PasswordError
	if errors.As(err, &pe) {
		pe.Wrong = pwd != ""
	}
	return o, err
}

// Provider 实现 share.Provider。解析、下载、登录共用一个 client：登录令牌一次只能由一个地方换新的。
type Provider struct{ c *client }

// New 创建 PikPak 平台。
func New(h *http.Client, accounts *account.Store) *Provider {
	return &Provider{c: newClient(h, accounts)}
}

// Leave 在软件退出时调用，马上返回：不再开始换令牌，正在换的最多再等 wait。换令牌用的那张用一次就作废，
// 请求发出去了却没收到新的，登录就丢了。返回的函数等到它换完、存好。
func (p *Provider) Leave(wait time.Duration) (saved func()) {
	p.c.leaving.Store(true)
	t := time.AfterFunc(wait, p.c.giveUp)
	return func() {
		p.c.authMu.Lock()
		defer p.c.authMu.Unlock()
		t.Stop()
	}
}

// Resolver 返回下载地址解析器。
func (p *Provider) Resolver() *Resolver {
	return &Resolver{c: p.c, tokens: map[string]passToken{}, space: engine.Space{Keeps: true}}
}

// Loginer 返回登录器。
func (p *Provider) Loginer() *Loginer { return &Loginer{c: p.c} }

// ID 返回平台 ID。
func (p *Provider) ID() string { return share.PikPak }

type session struct {
	c     *client
	id    string // 分享 ID
	pwd   string
	token string
	title string
	root  string // 链接直接指向分享里的某个文件夹时是它的 ID

	mu    sync.Mutex
	paths map[string]string // 文件夹 ID → 相对路径
	files map[string]file
}

// Open 打开分享。
func (p *Provider) Open(ctx context.Context, link share.Link, pwd string) (share.Session, error) {
	pwd = strings.TrimSpace(pwd)
	o, err := p.c.open(ctx, link.ID, pwd)
	if err != nil {
		return nil, err
	}
	s := &session{c: p.c, id: link.ID, pwd: pwd, token: o.PassToken, title: o.Title, root: link.Extra["sub"],
		paths: map[string]string{}, files: map[string]file{}}
	if s.title == "" {
		s.title = "PikPak 分享"
	}
	return s, nil
}

func (s *session) Title() string        { return s.title }
func (s *session) DownloadNote() string { return "" }

func (s *session) List(ctx context.Context, dirID string) ([]share.Entry, error) {
	parent := dirID
	if parent == "" {
		parent = s.root
	}
	s.mu.Lock()
	base := s.paths[dirID]
	s.mu.Unlock()
	out := []share.Entry{}
	seen := map[string]bool{}
	for page, token := 0, ""; ; page++ {
		var r struct {
			status
			Files []file `json:"files"`
			Next  string `json:"next_page_token"`
		}
		q := url.Values{"share_id": {s.id}, "parent_id": {parent}, "pass_code_token": {s.token}, "limit": {"100"},
			"thumbnail_size": {"SIZE_SMALL"}, "order": {"3"}, "folders_first": {"true"}, "page_token": {token}}
		err := s.c.get(ctx, "/drive/v1/share/detail", q, &r)
		var ae *apiError
		if errors.As(err, &ae) && dirID == "" && parent != "" { // 链接后半段指的是文件、不是文件夹：列整个分享
			parent, s.root = "", ""
			continue
		}
		if err == nil {
			err = r.err()
		}
		if err != nil {
			return nil, err
		}
		s.mu.Lock()
		for _, f := range r.Files {
			if seen[f.ID] {
				continue
			}
			seen[f.ID] = true
			e := share.Entry{ID: f.ID, Name: f.Name, IsDir: f.isDir(), Size: int64(f.Size), Path: f.Name, ModTime: modTime(f)}
			if base != "" {
				e.Path = base + "/" + f.Name
			}
			if e.IsDir {
				e.Size = -1
				s.paths[f.ID] = e.Path
			} else {
				s.files[f.ID] = f
			}
			out = append(out, e)
		}
		s.mu.Unlock()
		if r.Next == "" || r.Next == token || page >= 500 {
			return out, nil
		}
		token = r.Next
	}
}

func modTime(f file) int64 {
	for _, s := range []string{f.Modified, f.Created} {
		if t, err := time.Parse(time.RFC3339, s); err == nil {
			return t.Unix()
		}
	}
	return 0
}

// taskSource 是保存在下载任务里的信息。
type taskSource struct {
	Share string `json:"share"`
	Pwd   string `json:"pwd,omitempty"`
	File  string `json:"file"`
	Name  string `json:"name"`
	Size  int64  `json:"size"`
	Hash  string `json:"hash,omitempty"` // GCID

	Temp      string            `json:"temp,omitempty"`      // 转存到自己网盘后的文件 ID（下完放进回收站）
	Task      string            `json:"task,omitempty"`      // 还没等到结果的转存任务
	Asked     int64             `json:"asked,omitempty"`     // 什么时候请求转存的（Unix 秒），还不知道结果时才有
	LocalID   string            `json:"localId,omitempty"`   // 区分同一分享文件的多次添加
	Batch     map[string]string `json:"batch,omitempty"`     // 本次一起转存的其他文件 ID → 对应的本地任务
	AwaitCopy bool              `json:"awaitCopy,omitempty"` // 清理时还在等同批转存的回执，不代表已有删除权限
	TempOwner string            `json:"tempOwner,omitempty"`
	TempDir   string            `json:"tempDir,omitempty"`
	OriginDir string            `json:"originDir,omitempty"` // 接受转存请求时网盘给出的初始位置
	Confirmed bool              `json:"confirmed,omitempty"` // 网盘直接返回的转存任务或副本，按时间、内容查回的不算
}

func (s *session) TaskSource(e share.Entry) (json.RawMessage, error) {
	s.mu.Lock()
	f, ok := s.files[e.ID]
	s.mu.Unlock()
	if !ok {
		return nil, errors.New("找不到这个文件，请重新解析链接")
	}
	ts := taskSource{Share: s.id, Pwd: s.pwd, File: f.ID, Name: f.Name, Size: int64(f.Size), Hash: f.Hash}
	if f.partial() {
		ts.LocalID = rand.Text()
		s.c.plan.add(ts)
	}
	return json.Marshal(ts)
}

// Resolver 实现 queue.Resolver、queue.Finisher、queue.Sweeper：拿 PikPak 分享里文件的下载地址。
type Resolver struct {
	c     *client
	space engine.Space
	mu    sync.Mutex
	// 同一个分享的文件一起下时不用每个都重新打开一次分享
	tokens       map[string]passToken
	dir, dirUser string // 临时文件夹的 ID（按账号缓存）
}

type passToken struct {
	token string
	until time.Time
}

func (r *Resolver) passToken(ctx context.Context, ts taskSource, fresh bool) (string, error) {
	key := ts.Share + "\n" + ts.Pwd
	r.mu.Lock()
	t, ok := r.tokens[key]
	r.mu.Unlock()
	if ok && !fresh && time.Now().Before(t.until) {
		return t.token, nil
	}
	o, err := r.c.open(ctx, ts.Share, ts.Pwd)
	if err != nil {
		return "", err
	}
	r.mu.Lock()
	r.tokens[key] = passToken{o.PassToken, time.Now().Add(20 * time.Minute)}
	r.mu.Unlock()
	return o.PassToken, nil
}

// Resolve 拿下载地址（12 小时内有效，过期时引擎会再调一次）。不登录就给完整的直接下，
// 不给的才转存到自己网盘：直接下不占网盘空间，也不算账号的流量。
func (r *Resolver) Resolve(ctx context.Context, raw json.RawMessage, refresh bool) (*engine.Source, error) {
	var ts taskSource
	if err := json.Unmarshal(raw, &ts); err != nil || ts.File == "" {
		return nil, engine.Permanent(errors.New("任务数据损坏"))
	}
	ctx = r.c.pinUser(ctx)
	if ts.TempOwner != "" && r.c.user(ctx) != "" && r.c.user(ctx) != ts.TempOwner {
		return nil, engine.Permanent(staging.ErrAccountChanged)
	}
	r.c.plan.drop(ts)  // 已经轮到这个任务，后面的批次不再为它预存
	if ts.Temp != "" { // 已经转存好了：接着下自己网盘里那一份
		src, err := r.fromDrive(ctx, ts, ts.Temp, nil)
		if !gone(err) {
			return src, err
		}
		ts.Temp, ts.TempDir, ts.Confirmed = "", "", false // 那一份没了（比如你自己删了）：重新来
		r.c.plan.forget(ts)
	}
	if (ts.Task != "" || ts.Asked > 0) && r.c.loggedIn() { // 上次转存到一半
		return r.viaDrive(ctx, ts)
	}
	var res struct {
		status
		File file `json:"file_info"`
	}
	for attempt := 0; ; attempt++ {
		token, err := r.passToken(ctx, ts, refresh || attempt > 0)
		if err != nil {
			return nil, permanentIfGone(err)
		}
		q := url.Values{"share_id": {ts.Share}, "file_id": {ts.File}, "pass_code_token": {token}}
		if err := r.c.get(ctx, "/drive/v1/share/file_info", q, &res); err != nil {
			return nil, permanentIfGone(err)
		}
		err = res.err()
		var pe *share.PasswordError
		if errors.As(err, &pe) && attempt == 0 { // 密码令牌过期：重新打开一次分享
			res.status = status{}
			continue
		}
		if err != nil {
			return nil, permanentIfGone(err)
		}
		break
	}
	f := res.File
	if f.Size > 0 {
		ts.Size = int64(f.Size)
	}
	if f.Hash != "" {
		ts.Hash = f.Hash
	}
	if f.Name != "" {
		ts.Name = f.Name
	}
	link := f.link()
	var why error // 不登录下不全的原因
	if link == "" {
		if m := f.Audit.Message; f.Audit.Status != "" && f.Audit.Status != "STATUS_OK" && m != "" {
			return nil, engine.Permanent(fmt.Errorf("PikPak 不让下载这个文件：%s", m))
		}
		why = errNeedLogin
	} else if f.anonymous() < 1 && ts.Size > 0 {
		if got := r.c.given(ctx, link, ts.Size); got < ts.Size {
			why = partError(got, ts.Size)
		}
	}
	if why == nil {
		return source(link, ts), nil
	}
	if !r.c.loggedIn() {
		return nil, engine.Permanent(account.NeedLogin(why))
	}
	return r.viaDrive(ctx, ts)
}

// source 组成下载来源，下完按 GCID 校验。
func source(link string, ts taskSource) *engine.Source {
	h := http.Header{}
	h.Set("User-Agent", ua)
	src := &engine.Source{URL: link, Header: h, Size: ts.Size, FileName: ts.Name, MaxConns: maxConns}
	if hash := ts.Hash; len(hash) == 40 {
		src.Verify = func(ctx context.Context, p string) error { return verifyGCID(ctx, p, hash) }
		src.VerifyName = "GCID"
	}
	return src
}

// given 问服务器从头开始肯给多少：PikPak 说只给前面一部分的视频，先问清楚，不要下到一半才出错。
// 不能只看最后一个字节拿不拿得到：为了让网页播放器读到文件尾部的索引，最后一小段它也给，中间那段才是 416
// （实测一个 571 MB 的 WebM：给 0～60.5%，60.6%～95% 是 416，98% 以后又给）。
// 网络出错、服务器忙（429、5xx）时当作全都给，交给下载引擎重试。
func (c *client) given(ctx context.Context, link string, size int64) int64 {
	ctx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, link, nil)
	if err != nil {
		return size
	}
	req.Header.Set("User-Agent", ua)
	req.Header.Set("Range", "bytes=0-")
	resp, err := c.http.Do(req)
	if err != nil {
		return size
	}
	defer resp.Body.Close() // 只看响应头，内容不读
	switch {
	case resp.StatusCode == http.StatusPartialContent: // Content-Range: bytes 0-345697896/571346576
		var from, to int64
		if n, _ := fmt.Sscanf(resp.Header.Get("Content-Range"), "bytes %d-%d/", &from, &to); n == 2 && from == 0 {
			return min(to+1, size)
		}
	case resp.StatusCode >= 400 && resp.StatusCode < 500 && resp.StatusCode != http.StatusTooManyRequests:
		return 0
	}
	return size
}

// permanentIfGone：分享没了、密码不对这类重试也没用的，不再自动重试。
func permanentIfGone(err error) error {
	var pe *share.PasswordError
	if errors.Is(err, share.ErrNotFound) || errors.As(err, &pe) {
		return engine.Permanent(err)
	}
	return err
}

// verifyGCID 按 PikPak（迅雷）的 GCID 校验文件：分块算 SHA1，再把各块的 SHA1 连起来算一次 SHA1。
func verifyGCID(ctx context.Context, path, want string) error {
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	defer f.Close()
	st, err := f.Stat()
	if err != nil {
		return err
	}
	got, err := gcid(ctx, f, st.Size())
	if err != nil {
		return err
	}
	if !strings.EqualFold(got, want) {
		return errors.New("PikPak 校验失败（GCID 不一致）")
	}
	return nil
}

func gcid(ctx context.Context, r io.Reader, size int64) (string, error) {
	block := int64(256 << 10)
	for float64(size)/float64(block) > 512 && block < 2<<20 {
		block <<= 1
	}
	all := sha1.New()
	buf := make([]byte, block)
	for {
		if err := ctx.Err(); err != nil {
			return "", err
		}
		n, err := io.ReadFull(r, buf)
		if n > 0 {
			sum := sha1.Sum(buf[:n])
			all.Write(sum[:])
		}
		if err == io.EOF || err == io.ErrUnexpectedEOF {
			return hex.EncodeToString(all.Sum(nil)), nil
		}
		if err != nil {
			return "", err
		}
	}
}
