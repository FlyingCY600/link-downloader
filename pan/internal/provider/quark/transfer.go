package quark

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math/rand/v2"
	"net/http"
	"slices"
	"strings"
	"sync"
	"time"

	"pandl/internal/account"
	"pandl/internal/engine"
	"pandl/internal/provider/staging"
	"pandl/internal/share"
)

// tempDirName 是你网盘里存放临时转存文件的文件夹，只清理能证明属于本任务的副本。
const tempDirName = "PanDL临时转存（可删除）"

// codeOwnShare 是“用户禁止转存自己的分享”的错误码。
const codeOwnShare = 41017

// taskSource 是保存在下载任务里的信息。
type taskSource struct {
	PwdID      string `json:"pwdId"`
	Passcode   string `json:"passcode,omitempty"`
	FID        string `json:"fid"`
	ShareToken string `json:"-"`                 // 令牌绑定当前分享和登录，仅供本次请求，不读写旧任务中的旧令牌
	PdirFID    string `json:"pdirFid,omitempty"` // 文件在分享里所在文件夹（根目录为 "0"）
	Page       int    `json:"page,omitempty"`    // 解析时所在页。旧任务没有，页码也可能已经变动
	Size       int64  `json:"size"`
	Name       string `json:"name"`
	TempFID    string `json:"tempFid,omitempty"` // 转存到自己网盘后的文件 ID（下载完删除）
	TempDir    string `json:"tempDir,omitempty"`
	TempOwner  string `json:"tempOwner,omitempty"` // 同名用户不能共用清理权限
}

// Resolver 实现 queue.Resolver、queue.Finisher、queue.Sweeper。
type Resolver struct {
	client   *http.Client
	accounts *account.Store
	space    engine.Space

	mu      sync.Mutex
	dirFID  string // 临时文件夹的 fid（按账号缓存）
	dirUser string
}

// NewResolver 创建夸克下载地址解析器。
func NewResolver(client *http.Client, accounts *account.Store) *Resolver {
	return &Resolver{client: client, accounts: accounts}
}

func (r *Resolver) login() (account.Account, error) {
	acc, ok := r.accounts.Get(share.Quark)
	if !ok || len(acc.Cookies) == 0 {
		return account.Account{}, engine.Permanent(account.NeedLogin(errors.New(needLoginNote)))
	}
	return acc, nil
}

func tick() string {
	return fmt.Sprintf("&__dt=%d&__t=%d", 100+rand.IntN(900), time.Now().UnixMilli())
}

// apiErr 把夸克的错误码转成错误；未登录时返回登录失效。
func apiErr(r *apiResp, what string) error {
	// 网关可能给错误状态配上正常回包，或只给一个空对象，不能据此确认转存、清理或登录。
	if r.Status == http.StatusOK && r.Code == 0 {
		return nil
	}
	// 「登录服务繁忙」不是登录过期。
	if r.Status == http.StatusUnauthorized || (r.Code == 31001 && (r.Status == 0 || r.Status == http.StatusOK)) {
		return engine.Permanent(fmt.Errorf("夸克网盘%w", account.ErrExpired))
	}
	if r.Code == 0 {
		return fmt.Errorf("夸克未确认%s成功（HTTP %d，状态 %d）", what, r.httpStatus, r.Status)
	}
	return fmt.Errorf("夸克%s失败：%s（%d）", what, r.Message, r.Code)
}

var errFileGone = errors.New("夸克网盘中的文件已不存在")

// Resolve 复用已有转存回执。新任务先尝试免转存，只有不支持时才创建临时副本。
func (r *Resolver) Resolve(ctx context.Context, raw json.RawMessage, refresh bool) (*engine.Source, error) {
	var ts taskSource
	if err := json.Unmarshal(raw, &ts); err != nil {
		return nil, engine.Permanent(fmt.Errorf("任务数据损坏：%w", err))
	}
	acc, err := r.login()
	if err != nil {
		return nil, err
	}
	// 先刷新 cookie：下载服务器要校验会定期更换的 __puus。顺便拿到容量信息。
	used := acc
	merged, m, ferr := freshCookies(ctx, r.client, acc.Cookies)
	if ferr == nil && !sameCookies(merged, acc.Cookies) {
		acc.Cookies = merged
		_ = r.accounts.Refresh(used, acc) // 这期间用户退出了登录、换了账号的话，不能把旧的存回去
	}
	// 账号接口只给昵称，不足以区分两个用户。__puus 定期刷新，不能拿它区分登录。
	user := staging.Owner(acc.Cookies["__pus"])
	cookie := cookieString(acc.Cookies)
	var cleared json.RawMessage
	if ts.TempFID != "" {
		if ts.TempOwner != "" && ts.TempOwner != user {
			// 重新扫码会换登录标记。原目录、文件编号都能复核的仅继续下载，不恢复清理权限。
			if err := r.checkTemp(ctx, cookie, ts); err != nil {
				if errors.Is(err, staging.ErrRetained) {
					return nil, engine.Permanent(staging.ErrAccountChanged)
				}
				return nil, err
			}
		}
		link, err := r.downloadURL(ctx, cookie, ts.TempFID, ts.Size)
		if err == nil {
			r.space.Hold(ctx, ts.TempFID, ts.Size)
			return r.source(ctx, ts, link, cookie, nil), nil
		}
		if !errors.Is(err, errFileGone) {
			return nil, err
		}
		// 仅明确确认旧副本已删除时清掉回执，避免后续直连任务仍按旧编号清理。
		r.space.Release(ts.TempFID)
		ts.TempFID, ts.TempOwner, ts.TempDir = "", "", ""
		cleared, _ = json.Marshal(ts)
		if err := engine.PersistSource(ctx, cleared); err != nil {
			return &engine.Source{Persist: cleared}, err
		}
	}

	// 不持有转存回执的任务优先直接下载。需要转存时，立即复用刚核对过的本次令牌。
	engine.ReportPhase(ctx, "正在核对夸克分享文件")
	stoken, err := r.prepareShare(ctx, &ts, cookie)
	if err != nil {
		return nil, err
	}
	checkedAt := time.Now()
	direct, err := r.directShare(ctx, ts, cookie, stoken)
	if err != nil {
		return nil, err
	}
	if direct != "" {
		engine.ReportPhase(ctx, "直接下载夸克分享文件")
		return r.source(ctx, ts, direct, cookie, cleared), nil
	}
	const saving = "正在转存到你的夸克网盘（只清理能核对归属的副本）"
	engine.ReportPhase(ctx, saving)
	dir, err := r.tempDir(ctx, cookie, user, true)
	if err != nil {
		return nil, err
	}
	// 空间不够、但正在下的别的夸克文件下完会腾出来的：排队等（见 engine.Space）
	total := m.TotalCapacity
	err = r.space.Save(ctx, ts.Size,
		func(ctx context.Context) (int64, error) {
			_, now, err := freshCookies(ctx, r.client, acc.Cookies)
			if err != nil || now.TotalCapacity <= 0 {
				return 0, errors.New("查不到剩余空间")
			}
			total = now.TotalCapacity
			return max(0, now.TotalCapacity-now.UseCapacity), nil
		},
		func(ctx context.Context) (string, error) {
			engine.ReportPhase(ctx, saving)
			var fid string
			var err error
			if time.Since(checkedAt) > 30*time.Second {
				// 等待其他任务释放空间时令牌可能失效，重新核对。
				fid, err = r.save(ctx, &ts, cookie, dir)
			} else {
				fid, err = r.savePrepared(ctx, &ts, cookie, dir, stoken)
			}
			if err != nil && !errors.Is(err, engine.ErrFull) && !errors.Is(err, errOwnShare) && !account.NeedsLogin(err) && ctx.Err() == nil {
				// 软件开着的时候用户把临时文件夹删了（名字里就写着可删除）：重新建一个再试一次
				if now := r.newDir(ctx, cookie, user, dir); now != "" {
					dir = now
					fid, err = r.save(ctx, &ts, cookie, dir)
				}
			}
			ts.TempFID, ts.TempDir, ts.TempOwner = fid, dir, user
			return fid, err
		},
		func() { engine.ReportPhase(ctx, "你的夸克网盘空间不够，等前面的文件下完再转存") })
	if errors.Is(err, errOwnShare) {
		// 自己的分享：文件本来就在自己网盘里，直接下载，不转存。
		// 注意不设置 TempFID，这样下载完不会去删除你自己的原文件。
		ts.TempFID = ""
		engine.ReportPhase(ctx, "这是你自己的分享，直接下载网盘里的原文件")
		link, err := r.downloadURL(ctx, cookie, ts.FID, ts.Size)
		if err != nil {
			return nil, err
		}
		return r.source(ctx, ts, link, cookie, cleared), nil
	}
	var full *engine.FullError
	if errors.As(err, &full) {
		return nil, engine.Permanent(errors.New(full.Text("夸克网盘", total, r.leftovers(ctx, cookie, user))))
	}
	if err != nil {
		return nil, err
	}
	persist, _ := json.Marshal(ts)
	if err := engine.PersistSource(ctx, persist); err != nil {
		return &engine.Source{Persist: persist}, err
	}

	engine.ReportPhase(ctx, "正在获取下载地址")
	link, err := r.downloadURL(ctx, cookie, ts.TempFID, ts.Size)
	if err != nil {
		// 由队列持有临时文件，重试复用，删除任务时清理；不能尽力删除后丢弃 ID。
		return &engine.Source{Persist: persist}, err
	}
	return r.source(ctx, ts, link, cookie, persist), nil
}

// StagedBytes：正在下载的临时文件占了多少空间（下完就删，会腾出来）。
func (r *Resolver) StagedBytes() int64 { return r.space.Busy() }

// Stage 说明可能需要转存以及网盘剩余空间（实现 share.Stager，界面用它提前提醒）。
func (s *session) Stage(ctx context.Context) (share.Stage, error) {
	acc, ok := s.p.accounts.Get(share.Quark)
	if !ok || len(acc.Cookies) == 0 {
		return share.Stage{}, nil
	}
	st := share.Stage{Drive: "夸克网盘", Need: true, Optional: true, Why: "优先直接下载，必要时临时转存到你的夸克网盘", Free: -1}
	_, m, err := freshCookies(ctx, s.p.client, acc.Cookies)
	if err == nil && m.TotalCapacity <= 0 {
		err = errors.New("夸克没有返回容量")
	}
	if err != nil {
		return st, err
	}
	st.Free, st.Total = max(0, m.TotalCapacity-m.UseCapacity), m.TotalCapacity
	return st, nil
}

// errOwnShare：自己的分享，夸克不让转存。
var errOwnShare = errors.New("这是你自己的分享")

// save 把分享里的文件转存到临时文件夹 dir，返回转存后的文件 ID。
func (r *Resolver) save(ctx context.Context, ts *taskSource, cookie, dir string) (string, error) {
	stoken, err := r.prepareShare(ctx, ts, cookie)
	if err != nil {
		return "", err
	}
	return r.savePrepared(ctx, ts, cookie, dir, stoken)
}

func (r *Resolver) prepareShare(ctx context.Context, ts *taskSource, cookie string) (string, error) {
	// 用登录状态重新取分享令牌，并重新列一次文件所在的文件夹拿到新的文件令牌：
	// 文件令牌和取到它时的分享令牌、登录状态绑定，混用解析时（未登录）拿到的旧令牌会报 41020（token 校验异常）
	stoken, _, err := getStoken(ctx, r.client, cookie, ts.PwdID, ts.Passcode)
	if err != nil {
		var pe *share.PasswordError
		if errors.As(err, &pe) || errors.Is(err, share.ErrNotFound) {
			return "", engine.Permanent(err)
		}
		return "", err
	}
	pdir := ts.PdirFID
	if pdir == "" {
		pdir = "0"
	}
	if ts.ShareToken, err = r.shareToken(ctx, cookie, stoken, pdir, ts); err != nil {
		return "", err
	}
	return stoken, nil
}

func (r *Resolver) savePrepared(ctx context.Context, ts *taskSource, cookie, dir, stoken string) (string, error) {
	pdir := ts.PdirFID
	if pdir == "" {
		pdir = "0"
	}
	var sr apiResp
	if err := doJSON(ctx, r.client, http.MethodPost, apiBase+"/share/sharepage/save?"+common+tick(), map[string]any{
		"fid_list": []string{ts.FID}, "fid_token_list": []string{ts.ShareToken}, "to_pdir_fid": dir,
		"pwd_id": ts.PwdID, "stoken": stoken, "pdir_fid": pdir, "scene": "link",
	}, cookie, "", &sr); err != nil {
		return "", err
	}
	if sr.Code == codeOwnShare && (sr.Status == 0 || sr.Status == http.StatusBadRequest) {
		return "", errOwnShare
	}
	if err := apiErr(&sr, "转存"); err != nil {
		if isCapacity(&sr) {
			return "", engine.ErrFull
		}
		return "", engine.Permanent(err) // 例如分享已失效：重试没用
	}
	var task struct {
		TaskID string `json:"task_id"`
	}
	if err := json.Unmarshal(sr.Data, &task); err != nil || task.TaskID == "" {
		return "", errors.New("夸克转存没有返回任务编号")
	}
	return r.waitSave(ctx, cookie, task.TaskID)
}

func (r *Resolver) source(ctx context.Context, ts taskSource, link, cookie string, persist json.RawMessage) *engine.Source {
	h := http.Header{}
	h.Set("User-Agent", pcUA)
	h.Set("Cookie", cookie)
	h.Set("Referer", panBase+"/")
	// ReconnectSlow：有用户反馈非会员先快几秒再被限速、暂停一下再继续又快几秒——发现「先快后慢」就自动重连（用户同意这么做）
	// 大文件平分后单次请求可能长达数百 MiB。实测部分夸克节点在这种范围下
	// 从第一秒就很慢，无法触发先快后慢检测。只缩短单次 Range，不增加并发。
	src := &engine.Source{URL: link, Header: h, Size: ts.Size, FileName: ts.Name, Persist: persist,
		MaxChunk: 32 << 20, ReconnectSlow: true}
	// 夸克的下载服务器（阿里云 OSS）会在响应头里给出整个文件的 CRC64，下完用它校验。
	// 注意：夸克接口里的 md5 字段和文件真实的 MD5 对不上，不能用。
	if resp, err := engine.ProbeHeaders(ctx, r.client, link, h); err == nil {
		if v, ok := engine.ParseUint(resp.Get("X-Oss-Hash-Crc64ecma"), 64); ok {
			src.Verify = engine.VerifyCRC64(v)
			src.VerifyName = "CRC64"
		}
	}
	return src
}

// shareToken 每个任务只用本次登录和本次分享令牌查询，不复用其它请求取得的文件令牌。
func (r *Resolver) shareToken(ctx context.Context, cookie, stoken, pdir string, ts *taskSource) (string, error) {
	if ts.FID == "" {
		return "", engine.Permanent(errDirectoryChanged)
	}
	// 先查解析时的那一页。目录排序有变化时仍按原父目录、原编号从头找，不能拿同名文件代替。
	seen := make(map[string]struct{})
	limit := maxExtraPages
	for scan := 0; ; scan++ {
		page := scan
		if scan == 0 { // 第 0 轮只试页码提示，不计入后面的顺序查找
			if ts.Page <= 1 {
				continue
			}
			page = ts.Page
		}
		list, total, err := listSharePage(ctx, r.client, cookie, ts.PwdID, stoken, pdir, page)
		if err != nil {
			if scan == 0 && ctx.Err() == nil {
				continue // 目录缩短，原来的页码可能已经无效
			}
			return "", err
		}
		before := len(seen)
		for _, it := range list {
			if it.FID == ts.FID {
				if it.Dir || (ts.Size > 0 && it.Size != ts.Size) ||
					(ts.Name != "" && it.Name != ts.Name) {
					return "", engine.Permanent(errDirectoryChanged)
				}
				if strings.TrimSpace(it.ShareToken) == "" {
					return "", errors.New("夸克没有返回文件令牌，请重新解析分享")
				}
				ts.Page = page
				return it.ShareToken, nil
			}
			if scan > 0 {
				seen[it.FID] = struct{}{}
			}
		}
		if scan == 0 {
			continue
		}
		if len(list) < pageSize || (total > 0 && len(seen) >= total) {
			break
		}
		if len(seen) == before {
			return "", errDirectoryChanged
		}
		if limit == maxExtraPages && total > 0 {
			limit += reportedPages(total)
		}
		if page >= limit {
			return "", engine.Permanent(errTooManyPages)
		}
	}
	return "", engine.Permanent(errors.New("分享里已经找不到这个文件（可能被分享者删除了）"))
}

// waitSave 等转存任务完成，返回转存后的文件 ID。
func (r *Resolver) waitSave(ctx context.Context, cookie, taskID string) (string, error) {
	for i := 0; i < 60; i++ {
		var tr apiResp
		u := fmt.Sprintf("%s/task?%s&task_id=%s&retry_index=%d%s", apiBase, common, taskID, i, tick())
		if err := doJSON(ctx, r.client, http.MethodGet, u, nil, cookie, "", &tr); err != nil {
			return "", err
		}
		if err := apiErr(&tr, "转存"); err != nil {
			if isCapacity(&tr) {
				return "", engine.ErrFull
			}
			return "", engine.Permanent(err)
		}
		var d struct {
			TaskID string `json:"task_id"`
			Status int    `json:"status"`
			SaveAs struct {
				TopFIDs []string `json:"save_as_top_fids"`
			} `json:"save_as"`
		}
		if json.Unmarshal(tr.Data, &d) != nil || (d.TaskID != "" && d.TaskID != taskID) {
			return "", errors.New("夸克转存任务回执无法核对")
		}
		if d.Status == 2 && len(d.SaveAs.TopFIDs) == 1 && d.SaveAs.TopFIDs[0] != "" {
			return d.SaveAs.TopFIDs[0], nil
		}
		if d.Status == 2 {
			return "", errors.New("夸克转存未返回唯一的副本编号")
		}
		t := time.NewTimer(time.Duration(300+rand.IntN(500)) * time.Millisecond)
		select {
		case <-ctx.Done():
			t.Stop()
			return "", ctx.Err()
		case <-t.C:
		}
	}
	return "", errors.New("夸克转存超时，请稍后重试")
}

// downloadURL 获取自己网盘里文件的下载地址（用电脑客户端身份，避免网页版的大文件限制）。
func (r *Resolver) downloadURL(ctx context.Context, cookie, fid string, size int64) (string, error) {
	var dr apiResp
	if err := doJSON(ctx, r.client, http.MethodPost, downloadEndpoint(),
		map[string]any{"fids": []string{fid}}, cookie, pcUA, &dr); err != nil {
		return "", err
	}
	if dr.fileNotFound() {
		return "", errFileGone
	}
	if err := apiErr(&dr, "获取下载地址"); err != nil {
		return "", err
	}
	return dr.checkedLink(fid, size, nil)
}

// tempDir 找到（或创建）临时文件夹，返回它的 fid。
func (r *Resolver) tempDir(ctx context.Context, cookie, user string, create bool) (string, error) {
	r.mu.Lock()
	if r.dirFID != "" && r.dirUser == user {
		d := r.dirFID
		r.mu.Unlock()
		return d, nil
	}
	r.mu.Unlock()
	items, err := r.listDir(ctx, cookie, "0")
	if err != nil {
		return "", err
	}
	fid := ""
	for _, it := range items {
		if it.Dir && it.Name == tempDirName {
			fid = it.FID
			break
		}
	}
	if fid == "" {
		if !create {
			return "", nil
		}
		var cr apiResp
		if err := doJSON(ctx, r.client, http.MethodPost, apiBase+"/file?"+common, map[string]any{
			"pdir_fid": "0", "file_name": tempDirName, "dir_path": "", "dir_init_lock": false,
		}, cookie, "", &cr); err != nil {
			return "", err
		}
		if err := apiErr(&cr, "创建临时文件夹"); err != nil {
			return "", err
		}
		var d struct {
			FID string `json:"fid"`
		}
		if err := json.Unmarshal(cr.Data, &d); err != nil || d.FID == "" {
			return "", errors.New("夸克创建临时文件夹失败")
		}
		fid = d.FID
	}
	r.mu.Lock()
	r.dirFID, r.dirUser = fid, user
	r.mu.Unlock()
	return fid, nil
}

// newDir 重新找一次临时文件夹（没有就建）。和 old 不是同一个时返回新的，没变或者没查到时返回空。
func (r *Resolver) newDir(ctx context.Context, cookie, user, old string) string {
	r.mu.Lock()
	if r.dirFID == old {
		r.dirFID = ""
	}
	r.mu.Unlock()
	if now, err := r.tempDir(ctx, cookie, user, true); err == nil && now != old {
		return now
	}
	return ""
}

type driveItem struct {
	FID       string `json:"fid"`
	Name      string `json:"file_name"`
	Dir       bool   `json:"dir"`
	UpdatedAt int64  `json:"updated_at"` // 毫秒
}

func (r *Resolver) listDir(ctx context.Context, cookie, pdir string) ([]driveItem, error) {
	var out []driveItem
	for page := 1; page < 100; page++ {
		var lr apiResp
		u := fmt.Sprintf("%s/file/sort?%s&pdir_fid=%s&_page=%d&_size=100&_fetch_total=1&_fetch_sub_dirs=0&_sort=file_type:asc,updated_at:desc",
			apiBase, common, pdir, page)
		if err := doJSON(ctx, r.client, http.MethodGet, u, nil, cookie, "", &lr); err != nil {
			return nil, err
		}
		if err := apiErr(&lr, "读取文件列表"); err != nil {
			return nil, err
		}
		var d struct {
			List []driveItem `json:"list"`
		}
		if err := json.Unmarshal(lr.Data, &d); err != nil {
			return nil, errors.New("夸克文件列表无法识别")
		}
		out = append(out, d.List...)
		if len(d.List) < 100 || (lr.Meta.Total > 0 && len(out) >= lr.Meta.Total) {
			break
		}
	}
	return out, nil
}

func (r *Resolver) delete(ctx context.Context, cookie string, fids ...string) error {
	var dr apiResp
	if err := doJSON(ctx, r.client, http.MethodPost, apiBase+"/file/delete?"+common, map[string]any{
		"action_type": 2, "filelist": fids, "exclude_fids": []string{},
	}, cookie, "", &dr); err != nil {
		return err
	}
	if err := apiErr(&dr, "删除临时文件"); err != nil {
		if dr.fileNotFound() {
			return nil // 已经不在了
		}
		return err
	}
	return nil
}

// Finish 删除临时转存的文件（下载完成或任务被删除时调用）。
func (r *Resolver) Finish(ctx context.Context, raw json.RawMessage) error {
	var ts taskSource
	if err := json.Unmarshal(raw, &ts); err != nil || ts.TempFID == "" {
		return nil
	}
	if ts.TempOwner == "" || ts.TempDir == "" || ts.TempDir == "0" || ts.TempFID == ts.FID || ts.TempFID == ts.TempDir {
		return staging.ErrRetained
	}
	acc, err := r.login()
	if err != nil {
		return err // 没登录：留着，登录后再清理
	}
	if staging.Owner(acc.Cookies["__pus"]) != ts.TempOwner {
		return staging.ErrRetained
	}
	if r.accounts.Expired(share.Quark) {
		return staging.ErrAccountChanged
	}
	cookie := cookieString(acc.Cookies)
	if err := r.checkTemp(ctx, cookie, ts); err != nil {
		return err
	}
	if cur, ok := r.accounts.Get(share.Quark); !ok || staging.Owner(cur.Cookies["__pus"]) != ts.TempOwner || r.accounts.Expired(share.Quark) {
		return staging.ErrAccountChanged
	}
	if err := r.delete(ctx, cookie, ts.TempFID); err != nil {
		return err
	}
	r.space.Release(ts.TempFID)
	return nil
}

// 不用缓存的文件夹位置。用户可能已经挪走文件，或者把临时目录改成自己的目录。
func (r *Resolver) checkTemp(ctx context.Context, cookie string, ts taskSource) error {
	root, err := r.listDir(ctx, cookie, "0")
	if err != nil {
		return err
	}
	if !slices.ContainsFunc(root, func(d driveItem) bool { return d.Dir && d.FID == ts.TempDir && d.Name == tempDirName }) {
		return staging.ErrRetained
	}
	files, err := r.listDir(ctx, cookie, ts.TempDir)
	if err != nil {
		return err
	}
	if !slices.ContainsFunc(files, func(f driveItem) bool { return !f.Dir && f.FID == ts.TempFID }) {
		return staging.ErrRetained
	}
	return nil
}

// Sweep 共享目录里没有任务回执，不能按时间或本机的任务列表删除。只由 Finish 定向清理。
func (*Resolver) Sweep(context.Context, []json.RawMessage) error { return nil }

// isCapacity：夸克转存接口说网盘空间不够
func isCapacity(r *apiResp) bool {
	m := strings.ToLower(r.Message)
	return strings.Contains(m, "capacity") || strings.Contains(m, "容量") || strings.Contains(m, "空间")
}

// leftovers：临时文件夹里还有几个文件（暂停、失败的任务留下的，也占着空间）。
func (r *Resolver) leftovers(ctx context.Context, cookie, user string) int {
	dir, err := r.tempDir(ctx, cookie, user, false)
	if err != nil || dir == "" {
		return 0
	}
	items, err := r.listDir(ctx, cookie, dir)
	if err != nil {
		return 0
	}
	return len(items)
}
