package core

import (
	"cmp"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"path/filepath"
	"slices"
	"strconv"

	"pandl/internal/provider/staging"
	"pandl/internal/provider/telegram"
	"pandl/internal/queue"
	"pandl/internal/share"
)

// 展开目录后比较整批文件。换会话、勾选顺序不同仍能认出，改选子集或同名换件则不拦。
func submissionKey(provider, owner, source, dir string, files []share.Entry) string {
	items := slices.Clone(files)
	slices.SortFunc(items, func(a, b share.Entry) int {
		return cmp.Or(cmp.Compare(a.ID, b.ID), cmp.Compare(a.Path, b.Path), cmp.Compare(a.Name, b.Name),
			cmp.Compare(a.Size, b.Size), cmp.Compare(a.ModTime, b.ModTime))
	})
	h := sha256.New()
	enc := json.NewEncoder(h)
	_ = enc.Encode([]string{provider, owner, source, filepath.Clean(dir)})
	for _, f := range items {
		_ = enc.Encode(f)
	}
	return hex.EncodeToString(h.Sum(nil))
}

func (c *Core) shareOwner(provider string) string {
	acc, ok := c.accounts.Get(provider)
	if !ok {
		return ""
	}
	if provider == share.Quark {
		// 夸克 UID 可能只是重名的昵称。与临时转存一样，不用会自动换的 __puus。
		return staging.Owner(acc.Cookies["__pus"])
	}
	return acc.UID
}

// 重扫频道时标题、file_reference 和 access_hash 都可能变化。只核对账号、对话、消息和文档。
func telegramKey(user int64, dir string, reqs []queue.AddRequest) (string, error) {
	files := make([]share.Entry, 0, len(reqs))
	for _, req := range reqs {
		var src struct {
			Peer telegram.Peer `json:"peer"`
			Msg  int           `json:"msg"`
			Doc  int64         `json:"doc"`
		}
		if json.Unmarshal(req.Source, &src) != nil || src.Peer.Kind == "" || src.Msg <= 0 || src.Doc == 0 {
			return "", errors.New("无法确认 Telegram 文件，请重新扫描后再试")
		}
		id := fmt.Sprintf("%s:%d:%d:%d", src.Peer.Kind, src.Peer.ID, src.Msg, src.Doc)
		files = append(files, share.Entry{ID: id, Size: req.Size})
	}
	return submissionKey(telegram.ProviderID, strconv.FormatInt(user, 10), "", dir, files), nil
}

func (c *Core) submit(ctx context.Context, res *AddResult, key, repeat string, build func() []queue.AddRequest) error {
	var reqs []queue.AddRequest
	added, errs, duplicate, err := c.Queue.Submit(ctx, key, repeat, func() []queue.AddRequest {
		reqs = build()
		return reqs
	})
	res.Duplicate = duplicate
	if duplicate != "" {
		res.Errors = append(res.Errors, "这批文件已经在下载列表里，可以在那里查看进度、继续或重试")
	}
	res.Added = append(res.Added, added...)
	for i, e := range errs {
		if e != nil {
			res.Errors = append(res.Errors, fmt.Sprintf("%s：%v", reqs[i].Name, e))
		}
	}
	return err
}
