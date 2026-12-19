// Package quark 处理夸克网盘分享链接：校验提取码、列出文件（不需要登录）；
// 下载时优先用登录账号直接获取分享下载地址，必要时临时转存。
package quark

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"time"

	"pandl/internal/account"
	"pandl/internal/share"
)

const needLoginNote = "夸克网盘需要登录后才能下载（优先直接下载，必要时临时转存，只清理能核对归属的副本），请先扫码登录"

const expiredNote = "夸克网盘的登录已经失效，重新扫码登录后才能下载"

// Provider 实现 share.Provider。
type Provider struct {
	client   *http.Client
	accounts *account.Store
}

// New 创建夸克网盘平台。accounts 用来判断是否已登录。
func New(client *http.Client, accounts *account.Store) *Provider {
	return &Provider{client: client, accounts: accounts}
}

// ID 返回平台 ID。
func (p *Provider) ID() string { return share.Quark }

// fileInfo 是转存时需要的信息。
type fileInfo struct {
	share.Entry
	PdirFID string // 文件在分享里所在文件夹的 fid（根目录为 "0"）。转存时必须对得上，否则校验令牌失败（41020）
	Page    int    // 仅供查找，转存时按 fid 重新核对
}

type session struct {
	p        *Provider
	pwdID    string
	passcode string
	stoken   string
	title    string
	mu       sync.Mutex          // 保护 title、dirs、files（可以同时读取多个文件夹）
	dirs     map[string]string   // 文件夹 fid -> 相对路径
	files    map[string]fileInfo // fid -> 转存需要的信息
	pages    chan struct{}       // 限制同时在读的页数（整个分享共用，几个文件夹一起读时也不超过）
}

const (
	pageSize     = 100 // 夸克一页最多给 100 条（_size 填再大也只给 100）
	pageWorkers  = 8   // 同时读取的页数：4000 多个文件的文件夹一页一页读要 30 秒，8 页一起读 5 秒左右
	pageAttempts = 3   // 一页最多试几次
	// 仅限制无总数或超过已报页数后仍不断返回满页的异常情况。
	maxExtraPages = 1000
)

var (
	errDirectoryChanged = errors.New("夸克分享的文件夹内容有变化，未能完整读取，请重新解析")
	errTooManyPages     = errors.New("夸克一直没有返回目录末页，请稍后重新解析")
)

// 总数由服务返回，不能用它一次性分配内存，也不能向上取整时溢出。
func reportedPages(total int) int {
	if total <= 0 {
		return 0
	}
	return 1 + (total-1)/pageSize
}

// pageTimeout：一页超过这么久没读完就换个连接重试（以前卡住一页要等 60 秒，然后整个文件夹失败）。测试时改短。
var pageTimeout = 20 * time.Second

// shareItem 是分享列表里的一项。
type shareItem struct {
	FID        string `json:"fid"`
	Name       string `json:"file_name"`
	Size       int64  `json:"size"`
	Dir        bool   `json:"dir"`
	UpdatedAt  int64  `json:"updated_at"`
	ShareToken string `json:"share_fid_token"`
}

// listSharePage 列出分享里某个文件夹的一页。cookie 为空表示不登录。
func listSharePage(ctx context.Context, client *http.Client, cookie, pwdID, stoken, pdir string, page int) ([]shareItem, int, error) {
	q := url.Values{
		"pr": {"ucpro"}, "fr": {"pc"}, "pwd_id": {pwdID}, "stoken": {stoken}, "pdir_fid": {pdir},
		"force": {"0"}, "_page": {strconv.Itoa(page)}, "_size": {strconv.Itoa(pageSize)},
		"_fetch_banner": {"0"}, "_fetch_share": {"0"}, "_fetch_total": {"1"},
		"_sort": {"file_type:asc,file_name:asc"},
	}
	var r apiResp
	if err := doJSON(ctx, client, http.MethodGet, apiBase+"/share/sharepage/detail?"+q.Encode(), nil, cookie, "", &r); err != nil {
		return nil, 0, err
	}
	if r.Code != 0 {
		return nil, 0, fmt.Errorf("夸克：%s（%d）", r.Message, r.Code)
	}
	var d struct {
		List []shareItem `json:"list"`
	}
	if err := json.Unmarshal(r.Data, &d); err != nil {
		return nil, 0, errors.New("夸克返回的文件列表无法识别")
	}
	if len(d.List) > pageSize {
		return nil, 0, errDirectoryChanged
	}
	return d.List, r.Meta.Total, nil
}

// getStoken 用提取码换取分享令牌 stoken。cookie 为空表示不登录。
func getStoken(ctx context.Context, client *http.Client, cookie, pwdID, passcode string) (string, string, error) {
	var r apiResp
	if err := doJSON(ctx, client, http.MethodPost, apiBase+"/share/sharepage/token?pr=ucpro&fr=pc",
		map[string]string{"pwd_id": pwdID, "passcode": passcode}, cookie, "", &r); err != nil {
		return "", "", err
	}
	if r.Code != 0 {
		switch {
		// 先看是不是提取码的事：没填提取码（41008）、填错了（41007）时，夸克回的 status 也是 404，
		// 先看 status 就会当成「分享不存在」
		case r.Code == 41007 || r.Code == 41008 || strings.Contains(r.Message, "提取码") || strings.Contains(r.Message, "密码"):
			return "", "", &share.PasswordError{Label: "提取码", Wrong: passcode != ""}
		case r.Code == 41006 || r.Status == http.StatusNotFound:
			return "", "", fmt.Errorf("%w（%s）", share.ErrNotFound, r.Message)
		default:
			return "", "", fmt.Errorf("夸克：%s（%d）", r.Message, r.Code)
		}
	}
	var d struct {
		Stoken string `json:"stoken"`
		Title  string `json:"title"`
	}
	if err := json.Unmarshal(r.Data, &d); err != nil || d.Stoken == "" {
		return "", "", errors.New("夸克没有返回分享令牌")
	}
	return d.Stoken, d.Title, nil
}

// Open 用提取码换取 stoken。
func (p *Provider) Open(ctx context.Context, link share.Link, pwd string) (share.Session, error) {
	pwd = strings.TrimSpace(pwd)
	stoken, title, err := getStoken(ctx, p.client, "", link.ID, pwd)
	if err != nil {
		return nil, err
	}
	return &session{p: p, pwdID: link.ID, passcode: pwd, stoken: stoken, title: title,
		dirs: map[string]string{"0": ""}, files: map[string]fileInfo{}, pages: make(chan struct{}, pageWorkers)}, nil
}

func (s *session) Title() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.title
}

// DownloadNote：登录后为空（可以下载），未登录、登录失效时提示去登录。
func (s *session) DownloadNote() string {
	acc, ok := s.p.accounts.Get(share.Quark)
	switch {
	case !ok || len(acc.Cookies) == 0:
		return needLoginNote
	case s.p.accounts.Expired(share.Quark):
		return expiredNote
	}
	return ""
}

func (s *session) List(ctx context.Context, dirID string) ([]share.Entry, error) {
	if dirID == "" {
		dirID = "0"
	}
	s.mu.Lock()
	parentRel, ok := s.dirs[dirID]
	s.mu.Unlock()
	if !ok {
		return nil, errors.New("目录不存在")
	}

	// 先读第一页，拿到总条数；剩下的页同时读（按页号放回原来的位置，顺序不变）
	first, total, err := s.listPage(ctx, dirID, 1)
	if err != nil {
		return nil, err
	}

	var out []share.Entry
	files := make(map[string]fileInfo)
	page := 0
	more := true
	appendPage := func(items []shareItem) error {
		page++
		if page > reportedPages(total)+maxExtraPages && len(items) > 0 {
			return errTooManyPages
		}
		before := len(out)
		for _, it := range items {
			if it.FID == "" || it.FID == "0" {
				return errDirectoryChanged
			}
			rel := it.Name
			if parentRel != "" {
				rel = parentRel + "/" + it.Name
			}
			e := share.Entry{ID: it.FID, Name: it.Name, IsDir: it.Dir, Size: it.Size, Path: rel, ModTime: it.UpdatedAt / 1000}
			if it.Dir {
				e.Size = -1
			}
			if prev, ok := files[it.FID]; ok {
				if prev.Entry != e { // 同一编号的内容已经变化，不能拿前后两次的数据拼出一个任务
					return errDirectoryChanged
				}
				continue
			}
			files[it.FID] = fileInfo{Entry: e, PdirFID: dirID, Page: page}
			out = append(out, e)
		}
		more = len(items) == pageSize
		if more && len(out) == before {
			return errDirectoryChanged
		}
		return nil
	}
	if err := appendPage(first); err != nil {
		return nil, err
	}
	if more {
		// 预览期间可以继续展开子目录。文件的转存信息仍须等本次列表完整后才更新。
		s.mu.Lock()
		for _, e := range out {
			if e.IsDir {
				s.dirs[e.ID] = e.Path
			}
		}
		s.mu.Unlock()
		share.ReportListProgress(ctx, len(out), total, out[:len(out):len(out)])
	}
	for more && (total <= 0 || len(out) < total) {
		// 有总数时并发读，分批合并。没给总数或相邻页重叠时，按实际读到的不同编号继续找末页。
		last := min(reportedPages(total), page+4*pageWorkers)
		if last > page {
			rest, err := s.listPages(ctx, dirID, page+1, last, len(out), total)
			if err != nil {
				return nil, err
			}
			for _, items := range rest {
				if err := appendPage(items); err != nil {
					return nil, err
				}
			}
			continue
		}
		items, reported, err := s.listPage(ctx, dirID, page+1)
		if err != nil {
			return nil, err
		}
		if reported > 0 {
			if total > 0 && total != reported {
				return nil, errDirectoryChanged
			}
			total = reported
		}
		if err := appendPage(items); err != nil {
			return nil, err
		}
		share.ReportListProgress(ctx, len(out), total, nil)
	}
	if total > 0 && len(out) != total {
		return nil, errDirectoryChanged
	}
	if err := context.Cause(ctx); err != nil {
		return nil, err
	}
	// 读完后再登记。半途出错或取消时，不能让预览页覆盖上一次完整读取的文件信息。
	s.mu.Lock()
	for id, f := range files {
		if f.IsDir {
			s.dirs[id] = f.Path
		}
		s.files[id] = f
	}
	if dirID == "0" && s.title == "" && len(out) > 0 {
		s.title = out[0].Name
	}
	s.mu.Unlock()
	return out, nil
}

// listPages 同时读取第 from～to 页（最多 pageWorkers 页一起读），按页号顺序返回。
// 每读完一页报告一次进度；有一页怎么都读不出来就整个失败。
func (s *session) listPages(ctx context.Context, dirID string, from, to, loaded, total int) ([][]shareItem, error) {
	ctx, cancel := context.WithCancelCause(ctx)
	defer cancel(nil)
	out := make([][]shareItem, to-from+1)
	next := make(chan int)
	go func() {
		defer close(next)
		for p := from; p <= to; p++ {
			select {
			case next <- p:
			case <-ctx.Done():
				return
			}
		}
	}()
	var (
		wg sync.WaitGroup
		mu sync.Mutex
	)
	for w := 0; w < pageWorkers && w <= to-from; w++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for p := range next {
				list, reported, err := s.listPage(ctx, dirID, p)
				if err != nil {
					cancel(err)
					continue
				}
				if reported > 0 && reported != total {
					cancel(errDirectoryChanged)
					continue
				}
				mu.Lock()
				out[p-from] = list
				loaded += len(list)
				n := loaded
				mu.Unlock()
				share.ReportListProgress(ctx, n, total, nil)
			}
		}()
	}
	wg.Wait()
	if err := context.Cause(ctx); err != nil {
		return nil, err
	}
	return out, nil
}

// listPage 读取一页。网络卡住、断开或夸克一时出错时，等一下换个连接再试（最多 pageAttempts 次）。
func (s *session) listPage(ctx context.Context, dirID string, page int) ([]shareItem, int, error) {
	var err error
	for attempt := 0; attempt < pageAttempts; attempt++ {
		if attempt > 0 {
			select {
			case <-time.After(time.Duration(attempt) * time.Second):
			case <-ctx.Done():
				return nil, 0, context.Cause(ctx)
			}
		}
		if s.pages != nil {
			select {
			case s.pages <- struct{}{}:
			case <-ctx.Done():
				return nil, 0, context.Cause(ctx)
			}
		}
		actx, cancel := context.WithTimeout(ctx, pageTimeout)
		var list []shareItem
		var total int
		list, total, err = listSharePage(actx, s.p.client, "", s.pwdID, s.stoken, dirID, page)
		cancel()
		if s.pages != nil {
			<-s.pages
		}
		if err == nil {
			return list, total, nil
		}
		if ctx.Err() != nil {
			return nil, 0, context.Cause(ctx)
		}
	}
	if errors.Is(err, context.DeadlineExceeded) {
		err = errors.New("夸克网盘响应太慢，读取文件夹超时，请稍后重试")
	}
	return nil, 0, err
}

func (s *session) TaskSource(e share.Entry) (json.RawMessage, error) {
	s.mu.Lock()
	f, ok := s.files[e.ID]
	s.mu.Unlock()
	if !ok || e.IsDir || e != f.Entry {
		return nil, errors.New("找不到这个文件的信息，请重新解析")
	}
	return json.Marshal(taskSource{PwdID: s.pwdID, Passcode: s.passcode, FID: e.ID,
		PdirFID: f.PdirFID, Page: f.Page, Size: e.Size, Name: e.Name})
}
