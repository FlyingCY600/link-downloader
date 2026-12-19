package baidu

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"strings"

	"pandl/internal/account"
	"pandl/internal/engine"
	"pandl/internal/provider/staging"
	"pandl/internal/share"
)

// 百度不给非会员大文件的网页下载地址（见 download.go 的 errClientOnly），改成：
// 先转存到自己网盘的临时文件夹 → 用「下载自己网盘里的文件」的接口拿地址，副本留给用户核对清理。
// 速度还是百度给非会员的速度（2026-12 实测每秒 0.1 MB 左右），只是从「完全下不了」变成能下。
//
// 注意：不要用 filemetas 的 origin=dlna。那是给投屏用的地址，不限速，但拿来下载等于绕过非会员限速，
// 百度在查（非视频文件直接报 31329 hit illegal dlna），用户的账号可能被限制。

// tempDir 是自己网盘里存放临时转存文件的文件夹，沿用旧名称以便续传。
const tempDir = "/PanDL临时转存（可删除）"

// directMax 是非会员不用转存、能直接下载的大小（实测 39 MB 可以，60 MB 不行）。只用来提前提醒用户，
// 下载时总是先试直接下。
const directMax = 50 << 20

const webQuery = "channel=chunlei&web=1&app_id=250528&clienttype=0"

var (
	errGone        = errors.New("网盘里已经没有这个文件")
	errNeedCaptcha = errors.New("百度要求输入验证码")
)

// visit 是一次网盘会话：登录 cookie + 打开网页时百度下发的 cookie（BAIDUID、PANPSC 等）。
// 只带登录 cookie 时，百度会返回 9019（need verify）。
type visit struct {
	r        *Resolver
	c        *http.Client
	acc      account.Account
	referer  string
	bdstoken string // 网页版请求都带它；不带时也会返回 9019
	randsk   string // 证明输过提取码
	mixed    bool   // 在这个会话里试过「直接下载分享」（见 fromDrive）
}

func (v *visit) do(ctx context.Context, method, u string, form url.Values, referer string, out any) error {
	return v.r.do(ctx, v.c, method, u, form, referer, out)
}

// api 调网盘自己的接口（path 里可以带参数）。
func (v *visit) api(ctx context.Context, method, path string, form url.Values, out any) error {
	sep := "?"
	if strings.Contains(path, "?") {
		sep = "&"
	}
	return v.do(ctx, method, baseURL+path+sep+webQuery+"&bdstoken="+url.QueryEscape(v.bdstoken), form, v.referer, out)
}

// driveFile 是自己网盘里的一个文件。
type driveFile struct {
	FsID  flexInt `json:"fs_id"`
	Dir   flexInt `json:"isdir"`
	Path  string  `json:"path"`
	Size  flexInt `json:"size"`
	MTime flexInt `json:"server_mtime"`
	Dlink string  `json:"dlink"`
	Errno int     `json:"errno"`
}

func (f driveFile) id() string { return fmt.Sprint(int64(f.FsID)) }

// meta 查自己网盘里一个文件的信息（dlink：要不要下载地址）。fsid 不为空时还要核对是不是同一个文件。
func (v *visit) meta(ctx context.Context, path, fsid string, dlink bool) (driveFile, error) {
	target, _ := json.Marshal([]string{path})
	want := "0"
	if dlink {
		want = "1"
	}
	var r struct {
		Errno int         `json:"errno"`
		Info  []driveFile `json:"info"`
	}
	if err := v.api(ctx, http.MethodGet, "/api/filemetas?dlink="+want+"&target="+url.QueryEscape(string(target)), nil, &r); err != nil {
		return driveFile{}, err
	}
	if r.Errno == -6 {
		return driveFile{}, engine.Permanent(fmt.Errorf("百度网盘%w", account.ErrExpired))
	}
	if len(r.Info) > 0 && r.Info[0].Errno == 0 && r.Info[0].FsID != 0 {
		f := r.Info[0]
		if fsid != "" && f.id() != fsid {
			return driveFile{}, errGone // 同一个位置上换成了别的文件
		}
		return f, nil
	}
	if r.Errno == -9 || r.Errno == 12 || len(r.Info) > 0 && r.Info[0].Errno == -9 {
		return driveFile{}, errGone
	}
	return driveFile{}, fmt.Errorf("读取网盘里的文件信息失败（错误码 %d）", r.Errno)
}

// list 列出自己网盘的一个文件夹；文件夹不存在时返回 errGone。
func (v *visit) list(ctx context.Context, dir string) ([]driveFile, error) {
	var out []driveFile
	for page := 1; page < 100; page++ {
		var r struct {
			Errno int         `json:"errno"`
			List  []driveFile `json:"list"`
		}
		if err := v.api(ctx, http.MethodGet, fmt.Sprintf("/api/list?order=time&desc=1&num=%d&page=%d&dir=%s", pageSize, page, url.QueryEscape(dir)), nil, &r); err != nil {
			return nil, err
		}
		switch r.Errno {
		case 0:
		case -9:
			return nil, errGone
		case -6:
			return nil, engine.Permanent(fmt.Errorf("百度网盘%w", account.ErrExpired))
		default:
			return nil, fmt.Errorf("读取网盘文件夹失败（错误码 %d）", r.Errno)
		}
		out = append(out, r.List...)
		if len(r.List) < pageSize {
			break
		}
	}
	return out, nil
}

// quota 返回网盘还剩多少空间、一共多少。
func (v *visit) quota(ctx context.Context) (free, total int64, err error) {
	var r struct {
		Errno int     `json:"errno"`
		Total flexInt `json:"total"`
		Used  flexInt `json:"used"`
	}
	if err := v.api(ctx, http.MethodGet, "/api/quota?checkexpire=1&checkfree=1", nil, &r); err != nil {
		return -1, 0, err
	}
	if r.Errno == -6 {
		return -1, 0, engine.Permanent(fmt.Errorf("百度网盘%w", account.ErrExpired))
	}
	if r.Errno != 0 || r.Total <= 0 {
		return -1, 0, fmt.Errorf("查询网盘空间失败（错误码 %d）", r.Errno)
	}
	return max(0, int64(r.Total-r.Used)), int64(r.Total), nil
}

// ensureDir 保证临时文件夹存在。直接新建的话，已经有同名的时百度会另建一个带编号的，所以要先看有没有。
func (v *visit) ensureDir(ctx context.Context) error {
	v.r.mu.Lock()
	ok := v.r.dirReady == v.acc.UID && v.acc.UID != ""
	v.r.mu.Unlock()
	if ok {
		return nil
	}
	if _, err := v.list(ctx, tempDir); errors.Is(err, errGone) {
		var r struct {
			Errno int `json:"errno"`
		}
		if err := v.api(ctx, http.MethodPost, "/api/create?a=commit", url.Values{"path": {tempDir}, "isdir": {"1"}, "block_list": {"[]"}}, &r); err != nil {
			return err
		}
		if r.Errno != 0 {
			return fmt.Errorf("在百度网盘里新建临时文件夹失败（错误码 %d）", r.Errno)
		}
	} else if err != nil {
		return err
	}
	v.r.mu.Lock()
	v.r.dirReady = v.acc.UID
	v.r.mu.Unlock()
	return nil
}

// transferErrors 是转存接口的错误码（没列出来的用百度给的 show_msg）。
var transferErrors = map[int]string{
	-62: "访问太频繁，请过一会儿再试", -33: "一次转存的文件太多", 9013: "访问太频繁，请过一会儿再试", 9019: "要求安全验证，请在浏览器里打开这个分享、按提示验证后再试",
	111: "有别的转存还没完成，请稍后再试", 120: "转存的文件数超过了非会员的上限", 130: "转存的文件数超过了上限",
}

// save 把分享里的文件转存到临时文件夹。
func (v *visit) save(ctx context.Context, ts taskSource) (driveFile, error) {
	for attempt := 0; ; attempt++ {
		if err := v.ensureDir(ctx); err != nil {
			return driveFile{}, err
		}
		sekey, _ := url.QueryUnescape(v.randsk)
		q := url.Values{"shareid": {ts.ShareID}, "from": {ts.UK}, "sekey": {sekey}, "ondup": {"newcopy"}, "async": {"1"}}
		var r struct {
			Errno   int    `json:"errno"`
			ShowMsg string `json:"show_msg"`
			Info    []struct {
				Errno int `json:"errno"`
			} `json:"info"`
			Extra struct {
				List []struct {
					To   string  `json:"to"`
					ToID flexInt `json:"to_fs_id"`
				} `json:"list"`
			} `json:"extra"`
		}
		if err := v.api(ctx, http.MethodPost, "/share/transfer?"+q.Encode(), url.Values{"fsidlist": {"[" + ts.FsID + "]"}, "path": {tempDir}}, &r); err != nil {
			return driveFile{}, err
		}
		code := r.Errno
		if code == 12 && len(r.Info) > 0 && r.Info[0].Errno != 0 { // 12 = 有文件没转存成功，具体原因在 info 里
			code = r.Info[0].Errno
		}
		switch code {
		case 0:
			if len(r.Extra.List) != 1 || !inTemp(r.Extra.List[0].To) || r.Extra.List[0].ToID <= 0 {
				return driveFile{}, errors.New("百度转存后没有说文件存在哪里，请稍后重试")
			}
			return driveFile{Path: r.Extra.List[0].To, FsID: r.Extra.List[0].ToID, Size: flexInt(ts.Size)}, nil
		case -10, -32, 20:
			return driveFile{}, engine.ErrFull
		case -6:
			return driveFile{}, engine.Permanent(fmt.Errorf("百度网盘%w", account.ErrExpired))
		case 105, 115, 116, 117, 145:
			return driveFile{}, engine.Permanent(share.ErrNotFound)
		case 2, -7: // 临时文件夹刚被删掉了：重新建一个再来
			if attempt == 0 && !strings.Contains(r.ShowMsg, "已存在") {
				v.r.mu.Lock()
				v.r.dirReady = ""
				v.r.mu.Unlock()
				continue
			}
		}
		msg := transferErrors[code]
		if msg == "" {
			msg = strings.TrimSpace(r.ShowMsg)
		}
		if msg == "" {
			msg = "百度没有说原因"
		}
		return driveFile{}, fmt.Errorf("转存到你的百度网盘失败：%s（错误码 %d）", msg, code)
	}
}

// inTemp：仅认可临时文件夹下的直接子文件。
func inTemp(path string) bool {
	name, ok := strings.CutPrefix(path, tempDir+"/")
	return ok && name != "" && name != "." && name != ".." && !strings.ContainsAny(name, "/\\\x00")
}

// findOwn 在自己网盘里找分享出去的原文件：自己分享的文件百度不让转存，直接下原文件就行。
func (v *visit) findOwn(ctx context.Context, ts taskSource) (driveFile, error) {
	for page := 1; page <= 5; page++ {
		var r struct {
			Errno int         `json:"errno"`
			List  []driveFile `json:"list"`
		}
		path := fmt.Sprintf("/api/search?recursion=1&order=time&desc=1&num=%d&page=%d&dir=%%2F&key=%s", pageSize, page, url.QueryEscape(ts.Name))
		if err := v.api(ctx, http.MethodGet, path, nil, &r); err != nil {
			return driveFile{}, err
		}
		for _, f := range r.List {
			if f.id() == ts.FsID {
				return f, nil
			}
		}
		if len(r.List) < pageSize {
			break
		}
	}
	return driveFile{}, errGone
}

// 百度副本保留在网盘，不计入下载完成后会自动释放的空间。
func (*Resolver) StagedBytes() int64 { return 0 }

// Stage 说明下这个分享要不要先转存、网盘还剩多少（实现 share.Stager，界面用它提前提醒）。
func (s *session) Stage(ctx context.Context) (share.Stage, error) {
	acc, ok := s.p.accounts.Get(share.Baidu)
	if !ok || acc.Cookies["BDUSS"] == "" || acc.IsVIP {
		return share.Stage{}, nil
	}
	st := share.Stage{Drive: "百度网盘", Why: "百度不让非会员直接下 50 MB 以上的文件，会先临时转存到你的网盘", Min: directMax, Free: -1,
		After: "下载后会保留临时副本，请到百度网盘手动核对清理",
		Room:  "到百度网盘核对并清理不再需要的临时副本",
		Slow:  "百度对非会员限速，每秒大约 0.1 MB（1 GB 要 3 小时左右）"}
	if acc.UID != "" && acc.UID == s.uk {
		return st, nil // 自己的分享：直接下原文件，不用转存
	}
	st.Need = true
	v, err := NewResolver(s.p.client, s.p.accounts).visit(ctx, baseURL+"/disk/main")
	if err != nil {
		return st, err
	}
	st.Free, st.Total, err = v.quota(ctx)
	return st, err
}

// viaDrive 先转存到自己的网盘，再从自己网盘拿下载地址。
func (r *Resolver) viaDrive(ctx context.Context, v *visit, ts taskSource) (*engine.Source, error) {
	engine.ReportPhase(ctx, "正在转存到你的百度网盘（副本会保留，请手动核对清理）")
	var saved driveFile
	var total int64
	err := r.space.Save(ctx, ts.Size,
		func(ctx context.Context) (free int64, err error) {
			free, total, err = v.quota(ctx)
			return
		},
		func(ctx context.Context) (string, error) {
			f, err := v.save(ctx, ts)
			saved = f
			return "", err // 仅串行检查额度和转存，不登记将来会释放的空间。
		},
		func() {}) // Keeps 模式下空间不足立即返回，不会进入等待。
	var full *engine.FullError
	if errors.As(err, &full) {
		return nil, engine.Permanent(errors.New(full.Text("百度网盘", total, 0)))
	}
	if err != nil {
		return nil, err
	}
	// 马上记下来：暂停、出错或软件退出后，都能核对同一副本并继续使用。
	ts.TempPath, ts.TempFsID, ts.TempOwner = saved.Path, saved.id(), staging.Owner(v.acc.UID)
	persist, _ := json.Marshal(ts)
	if err := engine.PersistSource(ctx, persist); err != nil {
		return &engine.Source{Persist: persist}, err
	}
	engine.ReportPhase(ctx, "正在获取下载地址")
	src, err := r.fromDrive(ctx, v, ts, ts.TempPath, ts.TempFsID)
	if err != nil {
		return &engine.Source{Persist: persist}, err
	}
	src.Persist = persist
	return src, nil
}

// fromDrive 拿自己网盘里文件的下载地址。
// 同一个会话里试过「直接下载分享」（sharedownload）以后，百度给自己网盘文件签的地址是坏的
// （403，31362 sign error，2026-12 实测每次都这样），要换一个新会话再取。
func (r *Resolver) fromDrive(ctx context.Context, v *visit, ts taskSource, path, fsid string) (*engine.Source, error) {
	for attempt := 0; ; attempt++ {
		if v.mixed || attempt > 0 {
			var err error
			if v, err = r.visit(ctx, baseURL+"/disk/main"); err != nil {
				return nil, err
			}
		}
		if ts.TempOwner != "" && ts.TempOwner != staging.Owner(v.acc.UID) {
			return nil, engine.Permanent(staging.ErrAccountChanged)
		}
		f, err := v.meta(ctx, path, fsid, true)
		if err != nil {
			return nil, err
		}
		if f.Dlink == "" {
			return nil, errors.New("百度没有返回下载地址，请稍后重试")
		}
		src, err := r.source(ctx, v, ts, f.Dlink, int64(f.Size))
		var refused *engine.HTTPError
		if err == nil || attempt > 0 || !errors.As(err, &refused) {
			return src, err
		}
	}
}

// Finish 不向网盘发起删除。百度的删除请求只认路径，查完文件编号到请求
// 生效之间仍可能换入同名文件。已有副本仅上报保留，交给用户核对。
func (*Resolver) Finish(_ context.Context, raw json.RawMessage) error {
	var ts taskSource
	if err := json.Unmarshal(raw, &ts); err != nil || ts.TempPath == "" && ts.TempFsID == "" {
		return nil
	}
	return staging.ErrRetained
}

// Sweep 不扫描、清理共享目录。
func (*Resolver) Sweep(context.Context, []json.RawMessage) error { return nil }
