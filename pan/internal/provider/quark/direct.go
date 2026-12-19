package quark

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"strings"

	"pandl/internal/engine"
)

// directShare 只向夸克请求当前账号有权下载的分享文件。返回空地址且无错误，
// 表示本次不支持直接取链，可以改用原有的临时转存。其他错误不能触发云端写入。
func (r *Resolver) directShare(ctx context.Context, ts taskSource, cookie, stoken string) (string, error) {
	var dr apiResp
	body := map[string]any{
		"pwd_id": ts.PwdID, "stoken": stoken,
		"fids": []string{ts.FID}, "fids_token": []string{ts.ShareToken},
	}
	if err := doJSON(ctx, r.client, http.MethodPost, downloadEndpoint(), body, cookie, pcUA, &dr); err != nil {
		return "", err
	}
	if err := ctx.Err(); err != nil {
		return "", err
	}
	// 部分分享只能在个人网盘中下载。限流、服务故障或登录失效时留在原任务重试。
	if dr.fileNotFound() || (dr.Code == 23018 && dr.Status == http.StatusBadRequest) {
		return "", nil
	}
	if err := apiErr(&dr, "获取分享下载地址"); err != nil {
		return "", err
	}
	return dr.checkedLink(ts.FID, ts.Size, &ts.Name)
}

func downloadEndpoint() string { return apiBase + "/file/download?" + common + "&sys=win32&ve=2.5.56" }

func (dr *apiResp) fileNotFound() bool {
	return dr.Code == 41011 && dr.Status == http.StatusNotFound &&
		(dr.httpStatus == http.StatusOK || dr.httpStatus == http.StatusNotFound)
}

// 个人盘的旧回包可能只有地址，转存后也可能自动改名。分享直链则必须逐项核对。
func (dr *apiResp) checkedLink(fid string, size int64, shareName *string) (string, error) {
	var items []struct {
		ID   *string `json:"fid"`
		Name string  `json:"file_name"`
		Size *int64  `json:"size"`
		Link string  `json:"download_url"`
	}
	if dr.Status != http.StatusOK || json.Unmarshal(dr.Data, &items) != nil || len(items) != 1 || items[0].Link == "" {
		return "", errors.New("夸克没有返回可核对的下载信息")
	}
	f := items[0]
	if shareName != nil && (f.ID == nil || f.Name != *shareName || f.Size == nil) {
		return "", engine.Permanent(errDirectoryChanged)
	}
	if (f.ID != nil && *f.ID != fid) || (f.Size != nil && (shareName != nil || size > 0) && *f.Size != size) {
		return "", engine.Permanent(errDirectoryChanged)
	}
	// 探针和下载请求都带登录信息，不能把个人盘取链当成可信地址直接使用。
	u, err := url.Parse(f.Link)
	if err != nil || u.Scheme != "https" || u.User != nil || u.Host != u.Hostname() ||
		!strings.HasSuffix(strings.ToLower(u.Host), ".quark.cn") {
		return "", engine.Permanent(errors.New("夸克返回的下载地址无法核实，请重新解析"))
	}
	return f.Link, nil
}
