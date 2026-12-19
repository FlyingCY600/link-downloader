package pikpak

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"html"
	"log"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"time"

	"pandl/internal/account"
	"pandl/internal/engine"
	"pandl/internal/provider/staging"
	"pandl/internal/share"
)

// 登录用的是 PikPak 官方给第三方软件的授权（OAuth）：用户在 PikPak 自己的网页上点「授权」，软件只拿到一张令牌，
// 碰不到账号密码；在 PikPak 的「账号与安全 → 已连接的应用」里随时能收回。

const (
	appName = "链接解析下载器" // 授权页上显示的名字
	appUA   = "LinkDownloader"

	// authScope 是申请的权限，授权页只列出这里写了的。「永久删除」和「分享」PikPak 不给自己登记的程序（页面上不出现），
	// 所以临时文件下完只能放进回收站；转存别人的分享用不着「分享」这一项。
	authScope = "openid profile account files:manage"

	deviceGrant = "urn:ietf:params:oauth:grant-type:device_code"
)

// authPage 是官方的授权页（测试时替换）。
var authPage = "https://mypikpak.com/drive/auth-center"

// loginTTL 是一次登录最多等多久。
var loginTTL = 10 * time.Minute

// account.Account 的 Token 放访问令牌，Cookies 里放换新令牌要用的。
const (
	keyRefresh = "refresh"
	keyUntil   = "until" // 访问令牌到期的时间（Unix 秒）
	keyApp     = "app"
	keySecret  = "secret"
	keyPort    = "port"
	keyProven  = "proven"
)

// appKey：本软件在 PikPak 登记得到的编号也存在（加密的）账号文件里，单独占一个名字。退出登录时不删，下次不用重新登记
// （PikPak 的「已连接的应用」里也就只有一条）。
const appKey = share.PikPak + ".app"

var errExpired = engine.Permanent(fmt.Errorf("PikPak %w", account.ErrExpired))

// app 是本软件在 PikPak 登记得到的编号，port 是登记时写的、接收授权结果的本机端口。
type app struct{ id, secret, port string }

func (a app) redirect() string { return "http://127.0.0.1:" + a.port + "/callback" }

// tokens 是换令牌接口的返回。
type tokens struct {
	Access  string `json:"access_token"`
	Refresh string `json:"refresh_token"`
	Expires int64  `json:"expires_in"`
	Scope   any    `json:"scope"`
}

// scopes 返回用户在授权页上勾了哪些权限；看不出来时返回 nil（接口偶尔一项都不写，其实是给了的）。
func (t tokens) scopes() map[string]bool {
	got := map[string]bool{}
	add := func(v any) {
		list, _ := v.([]any)
		if s, ok := v.(string); ok {
			list = []any{s}
		}
		for _, one := range list {
			s, _ := one.(string)
			for _, name := range strings.FieldsFunc(s, func(r rune) bool { return r == ' ' || r == ',' || r == '+' }) {
				got[name] = true
			}
		}
	}
	add(t.Scope)
	if parts := strings.Split(t.Access, "."); len(parts) == 3 { // 访问令牌是 JWT 时里面也写着
		var claims map[string]any
		if raw, err := base64.RawURLEncoding.DecodeString(parts[1]); err == nil && json.Unmarshal(raw, &claims) == nil {
			add(claims["scope"])
			add(claims["scp"])
		}
	}
	for name := range got {
		if name == "account" || strings.HasPrefix(name, "files:") {
			return got
		}
	}
	return nil
}

// errNoManage：授权页上把「管理文件」的勾去掉了。
var errNoManage = errors.New("授权页上的「管理文件」没有勾上，没法转存和下载。请再登录一次，权限保持默认勾选")

func (t tokens) check() error {
	if t.Access == "" {
		return errors.New("PikPak 没有返回登录信息，请再登录一次")
	}
	if got := t.scopes(); got != nil && !got["files:manage"] && !got["files:purge"] {
		return errNoManage
	}
	return nil
}

// put 把令牌写进账号。
func (t tokens) put(acc account.Account, a app) account.Account {
	old := acc.Cookies
	acc.Token = t.Access
	life := t.Expires
	if life <= 0 {
		life = 3600
	}
	acc.Cookies = map[string]string{keyApp: a.id, keySecret: a.secret, keyRefresh: t.Refresh,
		keyUntil: strconv.FormatInt(time.Now().Unix()+life, 10)}
	if t.Refresh == "" { // 没有给新的换令牌：旧的接着用
		acc.Cookies[keyRefresh] = old[keyRefresh]
	}
	return acc
}

// grant 换令牌。
func (c *client) grant(ctx context.Context, a app, form url.Values, out *tokens) error {
	form.Set("client_id", a.id)
	form.Set("client_secret", a.secret)
	return c.send(ctx, http.MethodPost, userHosts, "/v1/auth/token", appHeader(""), form, out, false)
}

func appHeader(token string) http.Header {
	h := http.Header{}
	h.Set("User-Agent", appUA)
	if token != "" {
		h.Set("Authorization", "Bearer "+token)
	}
	return h
}

// bearer 返回登录的访问令牌，快到期时先换新的。old 是刚才用着被拒的那个：已经换过新的就直接用新的。
func (c *client) bearer(ctx context.Context, old string) (string, error) {
	c.authMu.Lock()
	defer c.authMu.Unlock()
	acc, ok := c.accounts.Get(share.PikPak)
	if !ok || acc.Token == "" {
		return "", engine.Permanent(account.NeedLogin(errors.New("还没有登录 PikPak，登录以后会自动接着下")))
	}
	if user, ok := ctx.Value(ownerKey{}).(string); ok && (user == "" || user != staging.Owner(acc.UID)) {
		return "", engine.Permanent(staging.ErrAccountChanged)
	}
	until, _ := strconv.ParseInt(acc.Cookies[keyUntil], 10, 64)
	if acc.Token != old && time.Now().Unix() < until-120 {
		return acc.Token, nil
	}
	if acc.Cookies[keyRefresh] == "" {
		return "", errExpired
	}
	if c.leaving.Load() {
		return "", errors.New("软件正在退出")
	}
	// 不跟着任务的暂停一起取消：换令牌用的那张用一次就作废，请求发出去了却没收到新的，登录就丢了（退出软件时见 Leave）
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 40*time.Second)
	defer cancel()
	defer context.AfterFunc(c.quit, cancel)()
	a := app{id: acc.Cookies[keyApp], secret: acc.Cookies[keySecret]}
	var t tokens
	err := c.grant(ctx, a, url.Values{"grant_type": {"refresh_token"}, "refresh_token": {acc.Cookies[keyRefresh]}}, &t)
	if lostLogin(err) {
		return "", errExpired // 用户在 PikPak 里移除了授权，或者太久没用
	}
	if err == nil && t.Access == "" {
		err = errors.New("PikPak 没有返回新的登录信息，稍后再试")
	}
	if err != nil {
		return "", err
	}
	if now, ok := c.accounts.Get(share.PikPak); !ok || now.Cookies[keyRefresh] != acc.Cookies[keyRefresh] {
		return "", errors.New("PikPak 的登录刚刚变了，请重试") // 换令牌的时候用户正好退出了登录、或者登了别的账号：不能再把旧账号存回去
	}
	acc = t.put(acc, a)
	if err := c.accounts.Put(acc); err != nil {
		log.Printf("保存 PikPak 登录信息失败：%v", err) // 内存里已经是新的，这次运行照样能用
	}
	return acc.Token, nil
}

func (c *client) loggedIn() bool {
	acc, ok := c.accounts.Get(share.PikPak)
	return ok && acc.Token != ""
}

func unauthorized(err error) bool {
	var ae *apiError
	var he *engine.HTTPError
	return errors.As(err, &ae) && (ae.Status == http.StatusUnauthorized || ae.Kind == "unauthenticated") ||
		errors.As(err, &he) && he.Code == http.StatusUnauthorized
}

// drive 用登录的账号调接口；令牌被拒时换一次新的再试（被拒的请求没有执行，重发不会重复）。
func (c *client) drive(ctx context.Context, method, path string, q url.Values, body, out any) error {
	if len(q) > 0 {
		path += "?" + q.Encode()
	}
	old := ""
	for {
		tok, err := c.bearer(ctx, old)
		if err != nil {
			return err
		}
		err = c.send(ctx, method, driveHosts, path, appHeader(tok), body, out, method == http.MethodGet)
		if !unauthorized(err) {
			return err
		}
		if old != "" {
			return errExpired
		}
		old = tok
	}
}

// Loginer 实现 account.Loginer。两种办法同时开着，哪个先成就用哪个：
//   - 在这台设备的浏览器里授权，完了浏览器跳回本机的一个临时地址（http://127.0.0.1:端口/callback），软件就收到了；
//   - 短码：别的设备（比如手机扫电脑上的二维码）打开授权页也行。PikPak 不肯给短码时就只有上面那种。
type Loginer struct {
	c   *client
	mu  sync.Mutex
	cur *attempt
}

// Provider 返回平台 ID。
func (l *Loginer) Provider() string { return share.PikPak }

// LoginToken：PikPak 没有能粘贴的凭证（浏览器里的令牌几小时就过期，而且不该让用户去翻）。
func (l *Loginer) LoginToken(context.Context, string) (*account.Account, error) {
	return nil, errors.New("PikPak 请用浏览器授权登录")
}

// saveApp 记下登记得到的编号。proven：用它登录成功过。
func (c *client) saveApp(a app, proven bool) {
	extra := map[string]string{keyPort: a.port}
	if proven {
		extra[keyProven] = "1"
	}
	if err := c.accounts.Put(account.Account{Provider: appKey, UID: a.id, Token: a.secret, Cookies: extra}); err != nil {
		log.Printf("保存 PikPak 程序编号失败：%v", err)
	}
}

// listen 打开接收授权结果的本机端口，并返回登记好的编号。上次登录成功过的编号接着用；
// 没成过（可能 PikPak 已经不认它了）或者登记时写的那个端口正被别的程序占着，就重新登记一个。
func (l *Loginer) listen(ctx context.Context) (app, net.Listener, error) {
	if saved, ok := l.c.accounts.Get(appKey); ok && saved.Cookies[keyProven] != "" {
		a := app{saved.UID, saved.Token, saved.Cookies[keyPort]}
		if ln, err := net.Listen("tcp", "127.0.0.1:"+a.port); err == nil {
			l.c.saveApp(a, false) // 登录成功了再算数
			return a, ln, nil
		}
	}
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return app{}, nil, fmt.Errorf("打不开本机端口：%w", err)
	}
	a := app{port: strconv.Itoa(ln.Addr().(*net.TCPAddr).Port)}
	body := map[string]any{"client_name": appName, "application_type": "native", "redirect_uris": []string{a.redirect()},
		"response_types": []string{"code"}, "token_endpoint_auth_method": "client_secret_post",
		"grant_types": []string{"authorization_code", "refresh_token", deviceGrant}}
	var r struct {
		ID     string `json:"client_id"`
		Secret string `json:"client_secret"`
	}
	register := func() error {
		return l.c.send(ctx, http.MethodPost, userHosts, "/v1/clients-registrations/openid-connect", appHeader(""), body, &r, false)
	}
	err = register()
	var ae *apiError
	if errors.As(err, &ae) { // 不让登记短码方式：只登记浏览器跳回来那种
		body["grant_types"] = []string{"authorization_code", "refresh_token"}
		err = register()
	}
	if err == nil && r.ID == "" {
		err = errors.New("PikPak 没有返回程序编号")
	}
	if err != nil {
		ln.Close()
		return app{}, nil, err
	}
	a.id, a.secret = r.ID, r.Secret
	return a, ln, nil
}

// device 是短码方式的返回。
type device struct {
	Code     string `json:"device_code"`
	User     string `json:"user_code"`
	URI      string `json:"verification_uri"`
	Complete string `json:"verification_uri_complete"`
	Expires  int64  `json:"expires_in"`
	Interval int64  `json:"interval"`
}

// link 是带着短码的完整网址，打开就不用手打短码。网页要靠网址里的编号和权限显示「谁在申请、要什么」，缺了就补上。
func (d device) link(a app) string {
	s := d.Complete
	if s == "" {
		s = d.URI
	}
	u, err := url.Parse(s)
	if err != nil || u.Scheme != "https" || u.Host == "" || d.Code == "" || d.User == "" {
		return ""
	}
	q := u.Query()
	for k, v := range map[string]string{"user_code": d.User, "client_id": a.id, "scope": authScope} {
		if q.Get(k) == "" {
			q.Set(k, v)
		}
	}
	u.RawQuery = q.Encode()
	return u.String()
}

func (l *Loginer) device(ctx context.Context, a app) (device, error) {
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	var d device
	err := l.c.send(ctx, http.MethodPost, userHosts, "/v1/auth/device/code", appHeader(""),
		url.Values{"client_id": {a.id}, "client_secret": {a.secret}, "scope": {authScope}}, &d, false)
	return d, err
}

// attempt 是正在进行的一次登录。
type attempt struct {
	c        *client
	id       string
	app      app
	state    string // 防止别的网页冒充授权结果
	verifier string // PKCE：证明来换令牌的和打开授权页的是同一个
	ln       net.Listener
	srv      *http.Server
	end      time.Time

	mu    sync.Mutex
	code  string // 短码方式的 device_code，空 = 用不了
	every time.Duration
	next  time.Time
	over  bool
	acc   *account.Account // 登录成功
	err   error            // 没成的原因
}

func random(n int) string {
	b := make([]byte, n)
	_, _ = rand.Read(b)
	return base64.RawURLEncoding.EncodeToString(b)
}

// page 是授权页的网址。
func (a *attempt) page() string {
	sum := sha256.Sum256([]byte(a.verifier))
	return authPage + "?" + url.Values{"response_type": {"code"}, "client_id": {a.app.id}, "redirect_uri": {a.app.redirect()},
		"scope": {authScope}, "state": {a.state}, "code_challenge": {base64.RawURLEncoding.EncodeToString(sum[:])},
		"code_challenge_method": {"S256"}, "prompt": {"consent"}}.Encode()
}

// StartQR 开始一次登录：返回要在浏览器里打开的授权页，PikPak 肯给短码时还有一个给别的设备扫的二维码。
func (l *Loginer) StartQR(ctx context.Context) (account.QRCode, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.drop()
	ap, ln, err := l.listen(ctx)
	if err != nil {
		return account.QRCode{}, err
	}
	d, err := l.device(ctx, ap)
	if err != nil {
		log.Printf("PikPak 没有给短码，只用浏览器授权：%v", err)
	}
	now := time.Now()
	a := &attempt{c: l.c, id: random(12), app: ap, state: random(24), verifier: random(48), ln: ln, end: now.Add(loginTTL)}
	link := d.link(ap)
	if link != "" {
		a.code, a.every = d.Code, time.Duration(max(d.Interval, 2))*time.Second
		a.next = now.Add(a.every)
		if d.Expires > 0 {
			a.end = now.Add(min(loginTTL, time.Duration(d.Expires)*time.Second))
		}
	}
	a.srv = &http.Server{Handler: http.HandlerFunc(a.callback), ReadHeaderTimeout: 10 * time.Second}
	go func() { _ = a.srv.Serve(ln) }()
	time.AfterFunc(time.Until(a.end), func() { _ = a.srv.Close() })
	l.cur = a
	return account.QRCode{ID: a.id, Content: link, Link: a.page(), Link2: link,
		Hint: "在浏览器里打开 PikPak 的授权页，登录后点「授权」（默认勾好的权限不要去掉），这里会自动完成"}, nil
}

// drop 结束上一次登录（调用时要拿着 l.mu）。
func (l *Loginer) drop() {
	if a := l.cur; a != nil {
		l.cur = nil
		_ = a.ln.Close() // 马上让出端口：下次登录还用它（登记时写死的）
		go func() {      // 已经连上的等页面发完再关
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			_ = a.srv.Shutdown(ctx)
		}()
	}
}

// redeem 用授权码或短码换令牌，再查一下是谁。
func (a *attempt) redeem(ctx context.Context, form url.Values) (*account.Account, error) {
	var t tokens
	if err := a.c.grant(ctx, a.app, form, &t); err != nil {
		return nil, err
	}
	if err := t.check(); err != nil {
		if errors.Is(err, errNoManage) { // 编号是好的，只是少勾了一项
			a.c.saveApp(a.app, true)
		}
		return nil, err
	}
	acc, err := a.c.profile(ctx, t.put(account.Account{Provider: share.PikPak}, a.app))
	if errors.Is(err, account.ErrExpired) {
		return nil, errors.New("PikPak 没有认这次授权，请再登录一次")
	}
	a.c.saveApp(a.app, true)
	return &acc, nil // 查不到名字（网络不好）不要紧，令牌是好的
}

// callback 接收浏览器从授权页跳回来时带的授权码。
func (a *attempt) callback(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path != "/callback" || r.Method != http.MethodGet || r.Host != "127.0.0.1:"+a.app.port {
		http.NotFound(w, r)
		return
	}
	q := r.URL.Query()
	if subtle.ConstantTimeCompare([]byte(q.Get("state")), []byte(a.state)) != 1 {
		reply(w, http.StatusBadRequest, "这个页面不是这次登录打开的", "请回到"+appName+"，重新点「登录」。")
		return
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if !a.over {
		if code := q.Get("code"); code == "" {
			a.declined()
		} else {
			ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
			defer cancel()
			a.finish(a.redeem(ctx, url.Values{"grant_type": {"authorization_code"}, "code": {code},
				"redirect_uri": {a.app.redirect()}, "code_verifier": {a.verifier}}))
		}
	}
	if a.err != nil {
		reply(w, http.StatusOK, "没有登录成功", a.err.Error()+"。请回到"+appName+"，重新点「登录」。")
		return
	}
	reply(w, http.StatusOK, "✓ 登录成功", "可以关掉这个页面，回到"+appName+"了。")
}

func (a *attempt) finish(acc *account.Account, err error) { a.over, a.acc, a.err = true, acc, err }

// declined：用户在授权页上点了取消。走得到这一步说明 PikPak 认这个编号，下次接着用，不用重新登记。
func (a *attempt) declined() {
	a.c.saveApp(a.app, true)
	a.finish(nil, errors.New("在授权页上点了取消"))
}

// reply 给浏览器一个简单的结果页。
func reply(w http.ResponseWriter, code int, title, text string) {
	h := w.Header()
	h.Set("Content-Type", "text/html; charset=utf-8")
	h.Set("Cache-Control", "no-store")
	h.Set("Referrer-Policy", "no-referrer")
	h.Set("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
	w.WriteHeader(code)
	_, _ = fmt.Fprintf(w, `<!doctype html><html lang="zh"><meta charset="utf-8"><meta name="viewport" content="width=device-width">`+
		`<title>%s</title><style>:root{color-scheme:light dark}body{font:16px/1.7 system-ui,sans-serif;max-width:32em;margin:18vh auto;`+
		`padding:0 24px;text-align:center}h1{font-size:22px}</style><h1>%s</h1><p>%s</p></html>`,
		html.EscapeString(title), html.EscapeString(title), html.EscapeString(text))
}

// PollQR 看登录好了没有。没成时状态是 QRRejected，错误是原因。
func (l *Loginer) PollQR(ctx context.Context, id string) (account.QRState, *account.Account, error) {
	l.mu.Lock()
	a := l.cur
	l.mu.Unlock()
	if a == nil || a.id != id {
		return account.QRExpired, nil, nil
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	now := time.Now()
	if !a.over && now.After(a.end) {
		return account.QRExpired, nil, nil
	}
	if !a.over && a.code != "" && !now.Before(a.next) {
		a.next = now.Add(a.every)
		acc, err := a.redeem(ctx, url.Values{"grant_type": {deviceGrant}, "device_code": {a.code}})
		var ae *apiError
		switch {
		case err == nil, errors.Is(err, errNoManage):
			a.finish(acc, err)
		case ctx.Err() != nil:
			return "", nil, ctx.Err()
		case errors.As(err, &ae):
			switch ae.Kind {
			case "authorization_pending":
			case "slow_down":
				a.every += 5 * time.Second
			case "access_denied":
				a.declined()
			default: // 短码用不了了：还可以在这台设备的浏览器里授权
				log.Printf("PikPak 短码登录用不了：%v", err)
				a.code = ""
			}
		}
	}
	if !a.over {
		return account.QRWaiting, nil, nil
	}
	l.mu.Lock()
	if l.cur == a {
		l.drop()
	}
	l.mu.Unlock()
	if a.err != nil {
		return account.QRRejected, nil, a.err
	}
	return account.QRConfirmed, a.acc, nil
}

// profile 查账号的名字和会员。令牌不认时返回 ErrExpired；别的错误（网络不好）只是查不到，acc 照样能用。
func (c *client) profile(ctx context.Context, acc account.Account) (account.Account, error) {
	var me struct {
		ID    string `json:"sub"`
		Name  string `json:"name"`
		Email string `json:"email"`
	}
	err := c.send(ctx, http.MethodGet, userHosts, "/v1/user/me", appHeader(acc.Token), nil, &me, true)
	if unauthorized(err) {
		return acc, account.ErrExpired
	}
	if err != nil {
		return acc, err
	}
	acc.UID, acc.Nickname = me.ID, me.Name
	if acc.Nickname == "" {
		acc.Nickname = maskEmail(me.Email)
	}
	var vip struct {
		Data struct {
			Status string `json:"status"`
			Type   string `json:"type"` // novip = 免费账号
			Expire string `json:"expire"`
		} `json:"data"`
	}
	if err := c.send(ctx, http.MethodGet, driveHosts, "/drive/v1/privilege/vip", appHeader(acc.Token), nil, &vip, true); err != nil {
		return acc, nil //nolint:nilerr // 查不到会员不影响登录
	}
	acc.IsVIP, acc.VIP = false, ""
	end, err := time.Parse(time.RFC3339, vip.Data.Expire)
	if vip.Data.Status == "ok" && vip.Data.Type != "" && vip.Data.Type != "novip" && err == nil && end.After(time.Now()) {
		acc.IsVIP, acc.VIP = true, "会员（"+end.Format("2006-01-02")+" 到期）"
	}
	return acc, nil
}

// maskEmail 把邮箱写成 ab***@gmail.com：界面上只用来认是哪个账号。
func maskEmail(s string) string {
	name, host, ok := strings.Cut(s, "@")
	if !ok || name == "" {
		return ""
	}
	r := []rune(name)
	return string(r[:min(2, len(r))]) + "***@" + host
}

// Check 看登录还有没有效，顺便更新名字和会员。
func (l *Loginer) Check(ctx context.Context, acc account.Account) (account.Account, error) {
	tok, err := l.c.bearer(ctx, "")
	for attempt := 0; err == nil; attempt++ {
		cur, ok := l.c.accounts.Get(share.PikPak) // 令牌可能刚换过新的，用最新的那份
		if !ok {
			return acc, account.ErrExpired
		}
		acc, err = l.c.profile(ctx, cur)
		if !errors.Is(err, account.ErrExpired) || attempt > 0 {
			// 查的时候别的任务可能又换过令牌；换成别的账号登录了的话不能混在一起
			if now, ok := l.c.accounts.Get(share.PikPak); ok && now.UID == cur.UID {
				acc.Token, acc.Cookies = now.Token, now.Cookies
			}
			return acc, err
		}
		tok, err = l.c.bearer(ctx, tok)
	}
	return acc, err
}
