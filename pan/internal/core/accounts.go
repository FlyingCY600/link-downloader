package core

import (
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"log"
	"time"

	qrcode "github.com/skip2/go-qrcode"

	"pandl/internal/account"
	"pandl/internal/share"
)

// AccountView 是给界面显示的账号信息（不含令牌等敏感信息）。
type AccountView struct {
	Provider     string `json:"provider"`
	ProviderName string `json:"providerName"`
	LoggedIn     bool   `json:"loggedIn"` // 本机保存着登录信息（失效了也算）
	Expired      bool   `json:"expired"`  // 网盘说这个登录已经失效
	Checked      bool   `json:"checked"`  // 这次运行里问过网盘，知道登录还有没有效
	UID          string `json:"uid"`
	LoginID      string `json:"loginId,omitempty"` // 仅本次运行有效，重新登录就换，不由账号信息生成
	Nickname     string `json:"nickname"`
	VIP          string `json:"vip"`
	IsVIP        bool   `json:"isVip"`
	ExpiresAt    int64  `json:"expiresAt"`
	CanLogin     bool   `json:"canLogin"` // 软件是否已支持这个网盘的登录
	Note         string `json:"note"`     // 补充说明
}

// 账号列表里显示的网盘（顺序固定）。
var accountProviders = []struct{ id, note string }{
	{share.Pan123, "支持 123云盘 App 或微信扫码登录。若需临时转存，副本会保留，请手动核对清理"},
	{share.Baidu, "用百度网盘 App 扫码登录（首页右上角“相机”）。非会员下大文件时会临时转存到你的网盘。副本会保留，请手动核对清理"},
	{share.Quark, "用夸克 App 扫码登录（首页右上角“扫一扫”）。优先直接下载，必要时临时转存到你的网盘，只自动清理能核对归属的临时副本"},
	{share.Mega, "Mega 分享链接不需要登录即可下载"},
	{share.PikPak, "在浏览器里授权登录（国内要开代理）。图片、音频和两分钟以内的视频不登录也能下，其他文件需要登录并临时转存。" +
		"下载后只将能核对归属的临时副本放进 PikPak 的回收站"},
}

func (c *Core) view(provider string) AccountView {
	c.loginMu.Lock()
	defer c.loginMu.Unlock()
	return c.viewLocked(provider)
}

func (c *Core) viewLocked(provider string) AccountView {
	v := AccountView{Provider: provider, ProviderName: share.ProviderName(provider)}
	for _, p := range accountProviders {
		if p.id == provider {
			v.Note = p.note
		}
	}
	_, v.CanLogin = c.loginers[provider]
	if a, ok := c.accounts.Get(provider); ok {
		if c.loginIDs[provider] == "" {
			c.loginIDs[provider] = newID()
		}
		v.LoginID = c.loginIDs[provider]
		v.LoggedIn = true
		v.Expired = c.accounts.Expired(provider)
		v.Checked = !c.askedAt(provider).IsZero()
		v.UID, v.Nickname, v.VIP, v.IsVIP, v.ExpiresAt = a.UID, a.Nickname, a.VIP, a.IsVIP, a.ExpiresAt
	}
	return v
}

// Accounts 返回所有网盘的登录状态。
func (c *Core) Accounts() []AccountView {
	out := make([]AccountView, 0, len(accountProviders))
	for _, p := range accountProviders {
		out = append(out, c.view(p.id))
	}
	return out
}

func (c *Core) loginer(provider string) (account.Loginer, error) {
	l := c.loginers[provider]
	if l == nil {
		return nil, fmt.Errorf("暂不支持登录：%s", share.ProviderName(provider))
	}
	return l, nil
}

// QRView 是界面显示的登录二维码。
type QRView struct {
	ID    string `json:"id"`
	Image string `json:"image"` // data:image/png;base64,...；没有二维码时为空
	Hint  string `json:"hint"`
	Link  string `json:"link,omitempty"`  // 在这台设备的浏览器里登录的网址（PikPak）
	Link2 string `json:"link2,omitempty"` // 备用网址
}

// StartQRLogin 生成登录二维码。
func (c *Core) StartQRLogin(ctx context.Context, provider string) (QRView, error) {
	l, err := c.loginer(provider)
	if err != nil {
		return QRView{}, err
	}
	qr, err := l.StartQR(ctx)
	if err != nil {
		return QRView{}, err
	}
	v := QRView{ID: qr.ID, Hint: qr.Hint, Link: qr.Link, Link2: qr.Link2}
	png := qr.Image
	if len(png) == 0 && qr.Content != "" {
		if png, err = qrcode.Encode(qr.Content, qrcode.Medium, 256); err != nil {
			return QRView{}, fmt.Errorf("生成二维码图片失败：%w", err)
		}
	}
	if len(png) > 0 {
		v.Image = "data:image/png;base64," + base64.StdEncoding.EncodeToString(png)
	}
	return v, nil
}

// QRPoll 是一次轮询扫码结果的返回。
type QRPoll struct {
	State   string       `json:"state"`             // waiting / scanned / confirmed / expired / rejected
	Message string       `json:"message,omitempty"` // 没成的原因
	Account *AccountView `json:"account,omitempty"`
}

// PollQRLogin 查询扫码结果；登录成功时自动保存账号。
func (c *Core) PollQRLogin(ctx context.Context, provider, id string) (QRPoll, error) {
	l, err := c.loginer(provider)
	if err != nil {
		return QRPoll{}, err
	}
	st, acc, err := l.PollQR(ctx, id)
	res := QRPoll{State: string(st)}
	if err != nil {
		if st != account.QRRejected {
			return QRPoll{}, err
		}
		res.Message = err.Error()
	}
	if st == account.QRConfirmed && acc != nil {
		v, err := c.saveLogin(*acc)
		if err != nil {
			return QRPoll{}, err
		}
		res.Account = &v
	}
	return res, nil
}

// LoginWithToken 用手动粘贴的登录凭证登录。
func (c *Core) LoginWithToken(ctx context.Context, provider, token string) (AccountView, error) {
	l, err := c.loginer(provider)
	if err != nil {
		return AccountView{}, err
	}
	acc, err := l.LoginToken(ctx, token)
	if err != nil {
		return AccountView{}, err
	}
	return c.saveLogin(*acc)
}

func (c *Core) saveLogin(acc account.Account) (AccountView, error) {
	c.loginMu.Lock()
	defer c.loginMu.Unlock()
	delete(c.loginIDs, acc.Provider)
	if err := c.accounts.Put(acc); err != nil {
		return AccountView{}, fmt.Errorf("保存账号失败：%w", err)
	}
	c.setAsked(acc.Provider, time.Now())
	return c.viewLocked(acc.Provider), nil
}

// AfterLogin 夸克的 UID 可能是重名的昵称。只允许本次登录的回信交接任务。
func (c *Core) AfterLogin(provider, loginID string, ids []string, wait bool) error {
	c.loginMu.Lock()
	defer c.loginMu.Unlock()
	if loginID == "" || c.loginIDs[provider] != loginID || c.accounts.Expired(provider) {
		return errors.New("登录状态已变，请核对后再继续")
	}
	for _, id := range ids {
		if err := c.Queue.AfterLogin(provider, id, wait); err != nil {
			return err
		}
	}
	return nil
}

// 问过网盘、知道登录有没有效以后，这么久之内不再问（网站登录的检查也是 10 分钟）。
// 回答是「失效」时隔得短：它会拦住下载，万一是网盘一时说错了，过一会儿重新打开就好。
const (
	askTTL     = 10 * time.Minute
	expiredTTL = 30 * time.Second
)

// 打开分享时顺便检查登录，分享读完以后最多再等这么久。
const askWait = 1500 * time.Millisecond

func (c *Core) askedAt(provider string) time.Time {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.asked[provider]
}

// fresh：刚问过，不用再问。
func (c *Core) fresh(provider string) bool {
	ttl := askTTL
	if c.accounts.Expired(provider) {
		ttl = expiredTTL
	}
	return time.Since(c.askedAt(provider)) < ttl
}

func (c *Core) setAsked(provider string, t time.Time) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if t.IsZero() {
		delete(c.asked, provider)
	} else {
		c.asked[provider] = t
	}
}

// RefreshAccount 问网盘：保存的登录还有没有效，顺便更新名字和会员。失效时返回的 Expired 为真（不算错误），
// 账号留着等用户重新登录；有错误表示没问到（比如断网）。10 分钟内问过的直接返回结果，force 为真时一定再问。
func (c *Core) RefreshAccount(ctx context.Context, provider string, force bool) (AccountView, error) {
	l, err := c.loginer(provider)
	if err != nil {
		return AccountView{}, err
	}
	mu := c.asking[provider]
	mu.Lock()
	defer mu.Unlock()
	if !force && c.fresh(provider) {
		return c.view(provider), nil
	}
	return c.ask(ctx, l)
}

// ask 真的去问一次（调用时要拿着 c.asking 里这个网盘的锁）。
func (c *Core) ask(ctx context.Context, l account.Loginer) (AccountView, error) {
	provider := l.Provider()
	acc, ok := c.accounts.Get(provider)
	if !ok {
		return c.view(provider), errors.New("还没有登录")
	}
	got, err := l.Check(ctx, acc)
	if errors.Is(err, account.ErrExpired) {
		c.accounts.SetExpired(acc)
	} else {
		if err != nil {
			return c.view(provider), err
		}
		if err := c.accounts.Refresh(acc, got); err != nil {
			log.Printf("保存%s的登录信息失败：%v", share.ProviderName(provider), err) // 内存里已经是新的；登录是有效的
		}
	}
	c.setAsked(provider, time.Now())
	return c.view(provider), nil
}

// askWhileOpening 打开分享时顺便问一下登录还有没有效，问完关闭返回的通道；不用问时返回 nil。
// 失效了的话分享卡片上直接说，不用等用户点了下载才失败。
func (c *Core) askWhileOpening(provider string) <-chan struct{} {
	if _, ok := c.accounts.Get(provider); !ok || !c.interactive || c.loginers[provider] == nil || c.fresh(provider) || !c.begin() {
		return nil
	}
	done := make(chan struct{})
	go func() {
		defer c.asks.Done()
		defer close(done)
		ctx, cancel := context.WithTimeout(c.base, 30*time.Second)
		defer cancel()
		if _, err := c.RefreshAccount(ctx, provider, false); err != nil && c.base.Err() == nil {
			log.Printf("没问到%s的登录还有没有效：%v", share.ProviderName(provider), err)
		}
	}()
	return done
}

// loginRefused：下载或清理临时文件时网盘说登录失效了。再问一次才算数：任务用的可能是重新登录之前的旧凭证。
func (c *Core) loginRefused(provider string) {
	if !c.begin() {
		return
	}
	defer c.asks.Done()
	l, mu := c.loginers[provider], c.asking[provider]
	if l == nil || mu == nil || !mu.TryLock() { // 一批任务会一起失败：已经有人在问了
		return
	}
	defer mu.Unlock()
	if c.accounts.Expired(provider) {
		return
	}
	ctx, cancel := context.WithTimeout(c.base, 30*time.Second)
	defer cancel()
	v, err := c.ask(ctx, l)
	if err == nil && v.Expired {
		log.Printf("%s的登录已经失效，要重新登录", share.ProviderName(provider))
	}
}

// Logout 退出登录（删除本机保存的凭证）。
func (c *Core) Logout(provider string) error {
	c.loginMu.Lock()
	defer c.loginMu.Unlock()
	delete(c.loginIDs, provider)
	c.setAsked(provider, time.Time{})
	return c.accounts.Delete(provider)
}
