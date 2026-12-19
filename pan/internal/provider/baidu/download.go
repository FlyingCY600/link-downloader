package baidu

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/http/cookiejar"
	"net/url"
	"strings"
	"sync"

	"pandl/internal/account"
	"pandl/internal/engine"
	"pandl/internal/provider/staging"
	"pandl/internal/share"
)

const needLoginNote = "百度网盘需要登录后才能下载，请先扫码登录"

const expiredNote = "百度网盘的登录已经失效，重新扫码登录后才能下载"

// 获取真实地址和下载时依次尝试的 User-Agent（百度会按 UA 区分客户端）。
var downloadUAs = []string{"netdisk;P2SP;3.0.20.88", "LogStatistic", ua}

// taskSource 是保存在下载任务里的信息。
type taskSource struct {
	Surl    string `json:"surl"` // 1 开头的完整短链 ID
	Pwd     string `json:"pwd,omitempty"`
	ShareID string `json:"shareId"`
	UK      string `json:"uk"`
	FsID    string `json:"fsId"`
	Size    int64  `json:"size"`
	Name    string `json:"name"`
	// 临时转存到自己网盘后的位置和文件编号，供续传核对，下载完保留副本。
	TempPath  string `json:"tempPath,omitempty"`
	TempFsID  string `json:"tempFsId,omitempty"`
	TempOwner string `json:"tempOwner,omitempty"`
}

// Resolver 实现 queue.Resolver、queue.Finisher、queue.Sweeper：用自己的账号获取分享文件的下载地址。
// 先试直接下（不转存）；百度不给地址时（非会员的大文件）临时转存到自己网盘，副本需手动核对清理。
type Resolver struct {
	client     *http.Client
	noRedirect *http.Client
	accounts   *account.Store
	space      engine.Space

	mu       sync.Mutex
	dirReady string           // 哪个账号的临时文件夹已经建好了
	refused  map[string]int64 // 账号 → 百度不给直接下的最小的文件大小：比它大的不用再试，直接转存
}

// NewResolver 创建百度下载地址解析器。
func NewResolver(client *http.Client, accounts *account.Store) *Resolver {
	nr := *client
	nr.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	return &Resolver{client: client, noRedirect: &nr, accounts: accounts, refused: map[string]int64{}, space: engine.Space{Keeps: true}}
}

// sharedownload 的错误码。
var shareDownloadErrors = map[int]string{
	-20: "百度要求输入验证码，请稍后再试",
	-9:  "文件已被删除",
	2:   "参数错误",
	112: "页面已过期",
	113: "签名错误",
	116: "分享不存在",
	118: "没有下载权限（可能是分享者禁止了下载）",
	121: "选择的文件太多",
}

// Resolve 获取下载地址。
func (r *Resolver) Resolve(ctx context.Context, raw json.RawMessage, refresh bool) (*engine.Source, error) {
	var ts taskSource
	if err := json.Unmarshal(raw, &ts); err != nil {
		return nil, engine.Permanent(fmt.Errorf("任务数据损坏：%w", err))
	}
	v, err := r.visit(ctx, baseURL+"/s/"+ts.Surl)
	if err != nil {
		return nil, err
	}
	// 已经转存过（暂停后继续、下载地址过期）：接着用
	if ts.TempPath != "" {
		if ts.TempOwner != "" && ts.TempOwner != staging.Owner(v.acc.UID) {
			return nil, engine.Permanent(staging.ErrAccountChanged)
		}
		if !inTemp(ts.TempPath) || ts.TempFsID == "" || ts.TempFsID == "0" {
			return nil, engine.Permanent(errors.New("临时文件信息不完整，请重新添加任务"))
		}
		src, err := r.fromDrive(ctx, v, ts, ts.TempPath, ts.TempFsID)
		if err == nil {
			return src, nil
		}
		if !errors.Is(err, errGone) {
			return nil, err
		}
		ts.TempPath, ts.TempFsID, ts.TempOwner = "", "", "" // 临时文件没了（比如清空了那个文件夹）：重新来
	}
	// 自己的分享：原文件就在自己网盘里，百度也不让转存，直接下它。
	// 不记 TempPath，避免将原文件误报为转存副本。
	own := v.acc.UID != "" && v.acc.UID == ts.UK
	if own {
		f, err := v.findOwn(ctx, ts)
		if err == nil {
			engine.ReportPhase(ctx, "这是你自己的分享，直接下载网盘里的原文件")
			return r.fromDrive(ctx, v, ts, f.Path, ts.FsID)
		}
		log.Printf("自己的分享，但没找到原文件：%v", err)
	}

	// 有提取码时先校验，拿到 randsk（证明输过提取码）
	if ts.Pwd != "" {
		v.randsk, err = verifyPassword(ctx, v.c, v.do, strings.TrimPrefix(ts.Surl, "1"), ts.Pwd)
		var wrong *share.PasswordError
		if errors.As(err, &wrong) || errors.Is(err, share.ErrNotFound) {
			return nil, engine.Permanent(err) // 提取码不对、分享没了：重试没用
		}
		if err != nil {
			return nil, err // 网络出错之类：过一会儿自动重试
		}
	}
	direct := errClientOnly
	if r.mayDirect(v.acc, ts.Size) {
		link, size, err := v.shareLink(ctx, ts, false)
		if err == nil {
			return r.source(ctx, v, ts, link, size)
		}
		if !errors.Is(err, errClientOnly) && !errors.Is(err, errNeedCaptcha) {
			return nil, err
		}
		if direct = err; errors.Is(err, errClientOnly) {
			r.refuse(v.acc, ts.Size)
		}
	}
	var src *engine.Source
	if own {
		err = engine.Permanent(errors.New("这是你自己的分享，但在你的网盘里找不到原文件（可能已经移走或删除了）"))
	} else {
		src, err = r.viaDrive(ctx, v, ts) // 转存不用输验证码：百度要验证码时也先试转存，尽量不打扰用户
	}
	if err == nil || src != nil || ctx.Err() != nil || !errors.Is(direct, errNeedCaptcha) {
		return src, err
	}
	log.Printf("转存不了，改成输入验证码直接下载：%v", err)
	link, size, err := v.shareLink(ctx, ts, true)
	if err != nil {
		return nil, err
	}
	return r.source(ctx, v, ts, link, size)
}

// mayDirect：值不值得试直接下载。非会员的大文件百度不给，试过一次就知道，后面一样大或更大的直接转存，少发几个请求。
func (r *Resolver) mayDirect(acc account.Account, size int64) bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	limit := r.refused[acc.UID]
	return acc.IsVIP || limit == 0 || size < limit
}

func (r *Resolver) refuse(acc account.Account, size int64) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if old := r.refused[acc.UID]; size > 0 && (old == 0 || size < old) {
		r.refused[acc.UID] = size
	}
}

// visit 用登录账号打开一次网盘网页（page），后面的接口都在这个会话里调。
func (r *Resolver) visit(ctx context.Context, page string) (*visit, error) {
	acc, ok := r.accounts.Get(share.Baidu)
	if !ok || acc.Cookies["BDUSS"] == "" {
		return nil, engine.Permanent(account.NeedLogin(errors.New(needLoginNote)))
	}
	pan, _ := url.Parse(baseURL + "/")
	jar, _ := cookiejar.New(nil)
	seedCookies(jar, pan, acc.Cookies)
	v := &visit{r: r, acc: acc, referer: page,
		c: &http.Client{Transport: r.client.Transport, Jar: jar, Timeout: r.client.Timeout}}
	if req, err := http.NewRequestWithContext(ctx, http.MethodGet, page, nil); err == nil {
		req.Header.Set("User-Agent", ua)
		if resp, err := v.c.Do(req); err == nil {
			io.Copy(io.Discard, io.LimitReader(resp.Body, 4<<20))
			resp.Body.Close()
		} else if ctx.Err() != nil {
			return nil, ctx.Err()
		}
	}
	var ls struct {
		Errno     int `json:"errno"`
		LoginInfo struct {
			Bdstoken string `json:"bdstoken"`
		} `json:"login_info"`
	}
	if err := v.do(ctx, http.MethodGet, baseURL+"/api/loginStatus?clienttype=0&app_id=250528&web=1&channel=chunlei", nil, page, &ls); err != nil {
		return nil, err
	}
	if ls.Errno == -6 {
		return nil, engine.Permanent(fmt.Errorf("百度网盘%w", account.ErrExpired))
	}
	v.bdstoken = ls.LoginInfo.Bdstoken
	return v, nil
}

// shareLink 用分享下载接口拿地址（不转存）。百度要验证码时：captcha 为真就弹出来让用户输，否则返回 errNeedCaptcha。
func (v *visit) shareLink(ctx context.Context, ts taskSource, captcha bool) (string, int64, error) {
	v.mixed = true
	// 取签名和时间戳
	var tc struct {
		Errno int `json:"errno"`
		Data  struct {
			Sign      string      `json:"sign"`
			Timestamp json.Number `json:"timestamp"`
		} `json:"data"`
	}
	u := fmt.Sprintf("%s/share/tplconfig?surl=%s&fields=sign,timestamp&channel=chunlei&web=1&app_id=250528&clienttype=0",
		baseURL, url.QueryEscape(ts.Surl))
	if err := v.do(ctx, http.MethodGet, u, nil, v.referer, &tc); err != nil {
		return "", 0, err
	}
	if tc.Errno != 0 || tc.Data.Sign == "" {
		if tc.Errno == -6 {
			return "", 0, engine.Permanent(fmt.Errorf("百度网盘%w", account.ErrExpired))
		}
		return "", 0, fmt.Errorf("获取百度下载签名失败（错误码 %d）", tc.Errno)
	}

	// 按网页版的写法：clienttype=0 + bdstoken
	sekey, _ := url.QueryUnescape(v.randsk)
	extra, _ := json.Marshal(map[string]string{"sekey": sekey})
	form := url.Values{
		"encrypt": {"0"}, "extra": {string(extra)}, "fid_list": {"[" + ts.FsID + "]"},
		"primaryid": {ts.ShareID}, "uk": {ts.UK}, "product": {"share"}, "type": {"nolimit"},
	}
	q := url.Values{
		"app_id": {"250528"}, "channel": {"chunlei"}, "clienttype": {"0"}, "web": {"1"},
		"sign": {tc.Data.Sign}, "timestamp": {tc.Data.Timestamp.String()}, "bdstoken": {v.bdstoken},
	}
	u = baseURL + "/api/sharedownload?" + q.Encode()
	var sd struct {
		Errno   int             `json:"errno"`
		ShowMsg string          `json:"show_msg"`
		ErrMsg  string          `json:"errmsg"`
		RawList json.RawMessage `json:"list"`
	}
	for attempt := 0; ; attempt++ {
		sd.Errno, sd.RawList = 0, nil
		if err := v.do(ctx, http.MethodPost, u, form, v.referer, &sd); err != nil {
			return "", 0, err
		}
		if sd.Errno != -20 {
			break
		}
		if !captcha {
			return "", 0, errNeedCaptcha
		}
		if attempt >= 3 {
			return "", 0, engine.Permanent(errors.New("百度验证码连续验证失败，请重试任务"))
		}
		code, token, err := requestCaptcha(ctx, v.c, v.do, "share", v.referer, attempt)
		if err != nil {
			return "", 0, err
		}
		form.Set("vcode_input", code)
		form.Set("vcode_str", token)
	}
	if sd.Errno != 0 {
		if sd.Errno == -6 {
			return "", 0, engine.Permanent(fmt.Errorf("百度网盘%w", account.ErrExpired))
		}
		msg, known := shareDownloadErrors[sd.Errno]
		if !known {
			msg = "百度返回错误"
		}
		if extra := strings.TrimSpace(sd.ShowMsg + " " + sd.ErrMsg); extra != "" {
			msg += "：" + extra
		}
		err := fmt.Errorf("百度网盘：%s（错误码 %d）", msg, sd.Errno)
		if sd.Errno == 112 { // 签名过期：重试会重新取签名
			return "", 0, err
		}
		return "", 0, engine.Permanent(err)
	}
	// 2026 年起（12 月实测）：非会员下大文件时，百度不给下载地址，list 换成一串加密数据，
	// 是交给「百度网盘」客户端用的（网页版这时也只能调起客户端）。以前这里报「无法识别的数据（HTTP 200）」
	if len(sd.RawList) > 0 && sd.RawList[0] == '"' {
		log.Printf("百度 sharedownload 只给了客户端用的加密数据（%d 字节），网页方式拿不到下载地址", len(sd.RawList))
		return "", 0, errClientOnly
	}
	var list []struct {
		Dlink string  `json:"dlink"`
		Size  flexInt `json:"size"`
	}
	if len(sd.RawList) > 0 {
		if err := json.Unmarshal(sd.RawList, &list); err != nil {
			return "", 0, fmt.Errorf("百度返回的下载列表格式变了：%w", err)
		}
	}
	if len(list) == 0 || list[0].Dlink == "" {
		return "", 0, errors.New("百度没有返回下载地址")
	}
	if ts.Size > 0 {
		return list[0].Dlink, ts.Size, nil
	}
	return list[0].Dlink, int64(list[0].Size), nil
}

// source 带登录 cookie 访问一次 dlink，拿到真实的文件地址。
func (r *Resolver) source(ctx context.Context, v *visit, ts taskSource, dlink string, size int64) (*engine.Source, error) {
	link, usedUA, err := r.realLink(ctx, dlink, cookieHeader(v.acc.Cookies))
	if err != nil {
		return nil, err
	}
	h := http.Header{}
	h.Set("User-Agent", usedUA)
	// 百度网页版下载地址单次请求最多 4MB（实测 8MB 就返回 403），而且换 UA 也会 403
	src := &engine.Source{URL: link, Header: h, Size: size, FileName: ts.Name, MaxChunk: maxChunk}
	if !v.acc.IsVIP {
		src.MaxConns = 1 // 非会员本来就被百度限速，多连接还容易触发风控
	}
	setVerify(ctx, r.client, src)
	return src, nil
}

// setVerify 读取下载服务器给出的校验值（Content-MD5 和 x-bs-meta-crc32），下完用它校验。
// 读不到时照常下载，只是不校验。
func setVerify(ctx context.Context, client *http.Client, src *engine.Source) {
	resp, err := engine.ProbeHeaders(ctx, client, src.URL, src.Header)
	if err != nil {
		return
	}
	md5 := strings.ToLower(strings.TrimSpace(resp.Get("Content-Md5")))
	crc, hasCRC := engine.ParseUint(resp.Get("X-Bs-Meta-Crc32"), 32)
	switch {
	case engine.IsMD5(md5) && hasCRC:
		src.Verify, src.VerifyName = engine.VerifyMD5OrCRC32(md5, uint32(crc)), "MD5"
	case engine.IsMD5(md5):
		src.Verify, src.VerifyName = engine.VerifyMD5(md5), "MD5"
	case hasCRC:
		src.Verify, src.VerifyName = engine.VerifyCRC32(uint32(crc)), "CRC32"
	}
}

// maxChunk 是百度下载地址单次请求允许的最大字节数。
const maxChunk = 4 << 20

// seedCookies 把账号 cookie 放进 cookie 罐。真实环境下设为 .baidu.com 域，这样百度各个子域名都能带上。
func seedCookies(jar http.CookieJar, pan *url.URL, cookies map[string]string) {
	domain := ""
	if h := pan.Hostname(); h == "baidu.com" || strings.HasSuffix(h, ".baidu.com") {
		domain = ".baidu.com"
	}
	var list []*http.Cookie
	for k, v := range cookies {
		ck := &http.Cookie{Name: k, Value: v, Path: "/", Domain: domain}
		if k == "STOKEN" {
			ck.Domain = "" // STOKEN 只属于网盘域名
		}
		list = append(list, ck)
	}
	jar.SetCookies(pan, list)
}

// do 用会话客户端发请求并解析 JSON。
func (r *Resolver) do(ctx context.Context, c *http.Client, method, u string, form url.Values, referer string, out any) error {
	var body io.Reader
	if form != nil {
		body = strings.NewReader(form.Encode())
	}
	req, err := http.NewRequestWithContext(ctx, method, u, body)
	if err != nil {
		return err
	}
	req.Header.Set("User-Agent", ua)
	req.Header.Set("Referer", referer)
	if form != nil {
		req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	}
	resp, err := c.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(io.LimitReader(resp.Body, 8<<20))
	if err != nil {
		return err
	}
	if err := json.Unmarshal(data, out); err != nil {
		return notJSON(u, resp, data)
	}
	return nil
}

// realLink 访问 dlink（不跟随跳转），从 Location 拿到真实地址。依次尝试几种 UA。
func (r *Resolver) realLink(ctx context.Context, dlink, cookie string) (string, string, error) {
	var lastErr error
	for _, agent := range downloadUAs {
		req, err := http.NewRequestWithContext(ctx, http.MethodGet, dlink, nil)
		if err != nil {
			return "", "", err
		}
		req.Header.Set("User-Agent", agent)
		req.Header.Set("Cookie", cookie)
		req.Header.Set("Range", "bytes=0-0")
		resp, err := r.noRedirect.Do(req)
		if err != nil {
			lastErr = err
			continue
		}
		body, _ := io.ReadAll(io.LimitReader(resp.Body, 64<<10))
		resp.Body.Close()
		switch {
		case resp.StatusCode >= 300 && resp.StatusCode < 400:
			if loc, err := resp.Location(); err == nil {
				return loc.String(), agent, nil
			}
		case resp.StatusCode == http.StatusOK || resp.StatusCode == http.StatusPartialContent:
			return dlink, agent, nil // dlink 本身就能直接下载
		default:
			lastErr = &engine.HTTPError{Code: resp.StatusCode, Status: resp.Status}
			log.Printf("百度下载地址被拒：HTTP %d，UA %s，%s", resp.StatusCode, agent, reToken.ReplaceAllString(string(body[:min(len(body), 300)]), "***"))
		}
	}
	if lastErr == nil {
		lastErr = errors.New("百度没有给出真实下载地址")
	}
	return "", "", fmt.Errorf("获取百度真实下载地址失败：%w", lastErr)
}

// errClientOnly：百度不给网页下载地址，只给了它自己客户端用的加密数据（非会员下大文件）。改成先转存到自己网盘再下。
var errClientOnly = errors.New("百度只允许用「百度网盘」客户端下载这个文件")
