package pan123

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
	"pandl/internal/engine"
	"pandl/internal/provider/staging"
)

// 临时转存：分享者的提取流量不够（5113）时，先把文件转存到自己网盘的临时文件夹，
// 再按“下载自己的文件”下载。网盘未确认转存目标 ID 时不自动删除。

const tempDirName = "PanDL临时转存（可删除）"

// codeNoTraffic 是“分享者提取流量不足”的错误码；下载自己网盘里的文件时也用它，意思是“自用下载流量不足”。
const codeNoTraffic = 5113

// ForceTransfer 为 true 时总是走临时转存（只给开发调试用）。
var ForceTransfer bool

// codeError 是 123 接口返回的业务错误。
type codeError struct {
	code int
	msg  string
}

func (e *codeError) Error() string { return e.msg }

func isCode(err error, code int) bool {
	var ce *codeError
	return errors.As(err, &ce) && ce.code == code
}

// ownFile 是自己网盘里的一个文件。
type ownFile struct {
	FileID       int64  `json:"FileId"`
	FileName     string `json:"FileName"`
	Type         int    `json:"Type"`
	Size         int64  `json:"Size"`
	Etag         string `json:"Etag"`
	S3KeyFlag    string `json:"S3KeyFlag"`
	ParentFileID int64  `json:"ParentFileId"`
	UpdateAt     string `json:"UpdateAt"`
}

// tempCache 按账号缓存临时文件夹 ID。
type tempCache struct {
	mu  sync.Mutex
	uid string
	id  int64
}

func (t *tempCache) forget() {
	t.mu.Lock()
	t.id = 0
	t.mu.Unlock()
}

// tempGone：临时转存的那一份已经不在临时文件夹里了（用户清空了文件夹，或者同一个账号的另一台设备当残留清理了）。查不到时算还在。
func (r *Resolver) tempGone(ctx context.Context, acc account.Account, id int64) bool {
	dir, err := r.tempDir(ctx, acc.Token, acc.UID, false)
	if err != nil {
		return false
	}
	if dir == 0 {
		return true
	}
	items, err := r.listDir(ctx, acc.Token, dir)
	for _, it := range items {
		if it.FileID == id {
			return false
		}
	}
	return err == nil
}

// transfer 把分享里的文件转存到临时文件夹，返回记下临时文件信息后的 taskSource。
func (r *Resolver) transfer(ctx context.Context, token, uid string, ts taskSource) (taskSource, error) {
	select {
	case r.transferGate <- struct{}{}:
		defer func() { <-r.transferGate }()
	case <-ctx.Done():
		return ts, ctx.Err()
	}
	engine.ReportPhase(ctx, "分享者的提取流量不够，正在临时转存到你的网盘，下载后请自行核对临时副本")
	ts.TempOwner = staging.Owner(uid)
	dir, err := r.tempDir(ctx, token, uid, true)
	if err != nil {
		return ts, err
	}
	out, err := r.saveTo(ctx, token, ts, dir)
	if err != nil && out.TempFileID == 0 && !account.NeedsLogin(err) && ctx.Err() == nil {
		// 软件开着的时候用户把临时文件夹删了（名字里就写着可删除）：重新建一个再试一次
		r.temp.forget()
		if now, e := r.tempDir(ctx, token, uid, true); e == nil && now != dir {
			return r.saveTo(ctx, token, ts, now)
		}
	}
	return out, err
}

// saveTo 把文件转存到文件夹 dir。
func (r *Resolver) saveTo(ctx context.Context, token string, ts taskSource, dir int64) (taskSource, error) {
	// 只认领本次操作新增的文件，不能借用其他任务已在下载的同内容文件。
	before, err := r.listDir(ctx, token, dir)
	if err != nil {
		return ts, err
	}
	existing := make(map[int64]bool, len(before))
	for _, it := range before {
		existing[it.FileID] = true
	}
	level := 0
	if ts.InSubdir {
		level = 1
	}
	taskID, err := r.copySave(ctx, token, ts, dir, level)
	if err != nil {
		// 网页版按“当前在不在子文件夹里”传 currentLevel，传错时换另一个值再试一次
		if id, err2 := r.copySave(ctx, token, ts, dir, 1-level); err2 == nil {
			taskID, err = id, nil
		}
	}
	if err != nil {
		return ts, err
	}
	engine.ReportPhase(ctx, "正在等待转存完成")
	if err := r.waitSave(ctx, token, taskID); err != nil {
		return ts, err
	}
	// 同一台设备串行转存，其他设备仍可能并发新增。唯一匹配只用来下载，不能用来清理。
	items, err := r.listDir(ctx, token, dir)
	if err != nil {
		return ts, err
	}
	var found *ownFile
	for i := range items {
		it := &items[i]
		if !existing[it.FileID] && it.FileID > 0 && it.Type == 0 && ts.Etag != "" && strings.EqualFold(it.Etag, ts.Etag) && (it.Size == 0 || it.Size == ts.Size) {
			if found != nil && found.FileID != it.FileID {
				return ts, engine.Permanent(errors.New("网盘同时新增了多份相同文件，无法确认转存结果，请先核对网盘里的临时副本"))
			}
			found = it
		}
	}
	if found == nil {
		return ts, errors.New("未找到本次转存的新文件，可能有同内容文件正在下载，请等待该任务结束后重试")
	}
	ts.TempFileID, ts.TempS3KeyFlag = found.FileID, found.S3KeyFlag
	persist, _ := json.Marshal(ts)
	if err := engine.PersistSource(ctx, persist); err != nil {
		return ts, err
	}
	return ts, nil
}

func (r *Resolver) copySave(ctx context.Context, token string, ts taskSource, dir int64, level int) (string, error) {
	var pwd any
	if ts.SharePwd != "" {
		pwd = ts.SharePwd
	}
	res, err := call(ctx, r.client, http.MethodPost, apiBase+"/restful/goapi/v1/file/copy/save", map[string]any{
		"fileList": []map[string]any{{
			"fileID": ts.FileID, "size": ts.Size, "etag": ts.Etag, "type": 0,
			"parentFileID": dir, "fileName": ts.Name, "driveID": 0,
		}},
		"shareKey": ts.ShareKey, "sharePwd": pwd, "currentLevel": level, "superAdmin": nil,
	}, token)
	if err != nil {
		return "", err
	}
	if loginGone(res.Code) {
		return "", errExpired
	}
	if res.Code != 0 {
		return "", engine.Permanent(&codeError{res.Code, fmt.Sprintf("123云盘转存失败：%s（%d）", res.Message, res.Code)})
	}
	var d struct {
		TaskID json.Number `json:"taskID"`
	}
	if err := json.Unmarshal(res.Data, &d); err != nil || d.TaskID == "" {
		var s struct {
			TaskID string `json:"taskID"`
		}
		if json.Unmarshal(res.Data, &s) != nil || s.TaskID == "" {
			return "", errors.New("123云盘转存没有返回任务编号")
		}
		return s.TaskID, nil
	}
	return d.TaskID.String(), nil
}

// waitSave 等转存任务完成（最多 2 分钟）。
func (r *Resolver) waitSave(ctx context.Context, token, taskID string) error {
	deadline := time.Now().Add(2 * time.Minute)
	for time.Now().Before(deadline) {
		res, err := call(ctx, r.client, http.MethodGet, apiBase+"/restful/goapi/v1/file/copy/save/get?taskID="+url.QueryEscape(taskID), nil, token)
		if err != nil {
			return err
		}
		if loginGone(res.Code) {
			return errExpired
		}
		if res.Code != 0 {
			return fmt.Errorf("查询 123云盘转存进度失败：%s（%d）", res.Message, res.Code)
		}
		var d struct {
			Status int    `json:"status"`
			Reason string `json:"reason"`
		}
		_ = json.Unmarshal(res.Data, &d)
		switch d.Status {
		case 0, 1: // 还在转存
		case 2:
			return nil
		default:
			msg := d.Reason
			if msg == "" {
				msg = fmt.Sprintf("状态 %d", d.Status)
			}
			return engine.Permanent(fmt.Errorf("123云盘转存失败：%s", msg))
		}
		select {
		case <-time.After(time.Second):
		case <-ctx.Done():
			return ctx.Err()
		}
	}
	return errors.New("123云盘转存超时")
}

// tempDir 找到（或创建）临时文件夹，返回它的 ID；create 为 false 且不存在时返回 0。
func (r *Resolver) tempDir(ctx context.Context, token, uid string, create bool) (int64, error) {
	r.temp.mu.Lock()
	if r.temp.id != 0 && r.temp.uid == uid {
		id := r.temp.id
		r.temp.mu.Unlock()
		return id, nil
	}
	r.temp.mu.Unlock()
	items, err := r.listDir(ctx, token, 0)
	if err != nil {
		return 0, err
	}
	var id int64
	for _, it := range items {
		if it.Type == 1 && it.FileName == tempDirName {
			id = it.FileID
			break
		}
	}
	if id == 0 {
		if !create {
			return 0, nil
		}
		res, err := call(ctx, r.client, http.MethodPost, apiBase+"/file/upload_request", map[string]any{
			"driveId": 0, "etag": "", "fileName": tempDirName, "parentFileId": 0,
			"size": 0, "type": 1, "duplicate": 1, "NotReuse": true, "event": "newCreateFolder",
		}, token)
		if err != nil {
			return 0, err
		}
		var d struct {
			Info ownFile `json:"Info"`
		}
		if loginGone(res.Code) {
			return 0, errExpired
		}
		if res.Code != 0 || json.Unmarshal(res.Data, &d) != nil || d.Info.FileID == 0 {
			return 0, fmt.Errorf("在 123云盘创建临时文件夹失败：%s（%d）", res.Message, res.Code)
		}
		id = d.Info.FileID
	}
	r.temp.mu.Lock()
	r.temp.uid, r.temp.id = uid, id
	r.temp.mu.Unlock()
	return id, nil
}

// listDir 列出自己网盘里的一个文件夹。
func (r *Resolver) listDir(ctx context.Context, token string, parent int64) ([]ownFile, error) {
	var out []ownFile
	for page := 1; page < 100; page++ {
		q := url.Values{
			"driveId": {"0"}, "limit": {"100"}, "next": {"0"}, "orderBy": {"file_id"}, "orderDirection": {"desc"},
			"parentFileId": {strconv.FormatInt(parent, 10)}, "trashed": {"false"}, "SearchData": {""},
			"Page": {strconv.Itoa(page)}, "OnlyLookAbnormalFile": {"0"}, "event": {"homeListFile"},
			"operateType": {"4"}, "inDirectSpace": {"false"},
		}
		res, err := call(ctx, r.client, http.MethodGet, apiBase+"/file/list/new?"+q.Encode(), nil, token)
		if err != nil {
			return nil, err
		}
		if loginGone(res.Code) {
			return nil, errExpired
		}
		if res.Code != 0 {
			return nil, fmt.Errorf("读取 123云盘文件列表失败：%s（%d）", res.Message, res.Code)
		}
		var d struct {
			Next     string    `json:"Next"`
			InfoList []ownFile `json:"InfoList"`
		}
		if err := json.Unmarshal(res.Data, &d); err != nil {
			return nil, errors.New("123云盘返回的文件列表无法识别")
		}
		out = append(out, d.InfoList...)
		if d.Next == "-1" || d.Next == "" || len(d.InfoList) == 0 {
			break
		}
	}
	return out, nil
}

// trash 把文件删到 123 回收站。
func (r *Resolver) trash(ctx context.Context, token string, files []ownFile) error {
	res, err := call(ctx, r.client, http.MethodPost, apiBase+"/file/trash", map[string]any{
		"driveId": 0, "operation": true, "fileTrashInfoList": files,
	}, token)
	if err != nil {
		return err
	}
	if loginGone(res.Code) {
		return errExpired
	}
	if res.Code != 0 {
		return fmt.Errorf("删除 123云盘临时文件失败：%s（%d）", res.Message, res.Code)
	}
	return nil
}

// Finish 当前转存接口只确认任务状态。列表的前后差集、同名、同内容都不能证明归属。
func (*Resolver) Finish(_ context.Context, raw json.RawMessage) error {
	var ts taskSource
	if err := json.Unmarshal(raw, &ts); err != nil || ts.TempFileID == 0 {
		return nil
	}
	return staging.ErrRetained
}

// Sweep 共享目录里没有任务回执，不能按时间或本机的任务列表删除。只由 Finish 定向清理。
func (*Resolver) Sweep(context.Context, []json.RawMessage) error { return nil }
