package baidu

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"pandl/internal/account"
	"pandl/internal/engine"
	"pandl/internal/provider/staging"
	"pandl/internal/share"
)

// fakeDrive 在假百度上再加一个「自己的网盘」：转存、列文件、查空间、删除。
type fakeDrive struct {
	*fakeBaidu
	mu           sync.Mutex
	files        map[string]*dfile // 路径 → 文件
	dirs         map[string]bool
	total        int64
	next         int64
	mode         string // 分享下载接口怎么回：client = 只给客户端用的加密数据；captcha = 要验证码；空 = 正常给地址
	transfer     int    // 转存接口返回的错误码
	calls        []string
	size         int64 // 分享里文件的大小（转存后占的空间）
	lastDlink    string
	badSigns     int          // 再签几次坏地址
	beforeDelete func(string) // 服务端按路径删除前，模拟另一设备换入同名文件
}

type dfile struct {
	id, size, mtime int64
}

func (d *fakeDrive) used() (n int64) {
	for _, f := range d.files {
		n += f.size
	}
	return n
}

func (d *fakeDrive) count(name string) (n int) {
	d.mu.Lock()
	defer d.mu.Unlock()
	for _, c := range d.calls {
		if c == name {
			n++
		}
	}
	return n
}

func newFakeDrive(t *testing.T) (*fakeDrive, *Resolver, *account.Store) {
	f := newFakeBaidu(t)
	d := &fakeDrive{fakeBaidu: f, files: map[string]*dfile{}, dirs: map[string]bool{}, total: 20 << 30, next: 1000, size: int64(len(f.content))}
	old := f.srv.Config.Handler
	js := func(w http.ResponseWriter, v any) { _ = json.NewEncoder(w).Encode(v) }
	f.srv.Config.Handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_ = r.ParseForm()
		q := r.URL.Query()
		d.mu.Lock()
		defer d.mu.Unlock()
		name := strings.TrimPrefix(r.URL.Path, "/api/")
		d.calls = append(d.calls, name)
		own := func() bool { // 自己网盘的接口都要登录 + bdstoken
			if !hasCookie(r, "BDUSS", "REAL") || q.Get("bdstoken") != "BDSTOKEN" {
				js(w, map[string]any{"errno": -6})
				return false
			}
			return true
		}
		switch r.URL.Path {
		case "/api/sharedownload":
			http.SetCookie(w, &http.Cookie{Name: "MIXED", Value: "1", Path: "/"})
			switch d.mode {
			case "client":
				js(w, map[string]any{"errno": 0, "list": "3mCrypted/Data+For=Client"})
				return
			case "captcha":
				if r.PostForm.Get("vcode_input") == "" {
					js(w, map[string]any{"errno": -20})
					return
				}
			}
		case "/api/quota":
			if own() {
				js(w, map[string]any{"errno": 0, "total": d.total, "used": d.used(), "free": d.total}) // free 是「免费空间」，不是剩余
			}
			return
		case "/api/list":
			if !own() {
				return
			}
			dir := q.Get("dir")
			if !d.dirs[dir] {
				js(w, map[string]any{"errno": -9})
				return
			}
			list := []any{}
			for p, x := range d.files {
				if strings.HasPrefix(p, dir+"/") {
					list = append(list, map[string]any{"fs_id": x.id, "path": p, "size": x.size, "server_mtime": x.mtime})
				}
			}
			js(w, map[string]any{"errno": 0, "list": list})
			return
		case "/api/create":
			if own() {
				p := r.PostForm.Get("path")
				if d.dirs[p] { // 和真的百度一样：已经有了会另建一个带编号的
					p += "(1)"
				}
				d.dirs[p] = true
				js(w, map[string]any{"errno": 0, "path": p})
			}
			return
		case "/share/transfer":
			if !own() {
				return
			}
			dir := r.PostForm.Get("path")
			switch {
			case d.transfer != 0:
				js(w, map[string]any{"errno": d.transfer, "show_msg": "转存出错"})
			case q.Get("sekey") != "RAND=" || q.Get("shareid") != "111" || !hasCookie(r, "BDCLND", "RAND%3D"):
				js(w, map[string]any{"errno": -9})
			case !d.dirs[dir]:
				js(w, map[string]any{"errno": 2, "show_msg": "目标目录不存在"})
			case q.Get("from") == "1100861949715":
				js(w, map[string]any{"errno": 2, "show_msg": "文件已存在"}) // 自己的分享
			case d.used()+d.size > d.total:
				js(w, map[string]any{"errno": 12, "info": []any{map[string]any{"errno": -32}}})
			default:
				d.next++
				p := dir + "/测试.bin"
				for i := 1; d.files[p] != nil; i++ {
					p = fmt.Sprintf("%s/测试(%d).bin", dir, i)
				}
				d.files[p] = &dfile{d.next, d.size, time.Now().Unix()}
				js(w, map[string]any{"errno": 0, "info": []any{map[string]any{"errno": 0}}, "extra": map[string]any{"list": []any{map[string]any{"to": p, "to_fs_id": d.next}}}})
			}
			return
		case "/api/filemetas":
			if !own() {
				return
			}
			var ps []string
			_ = json.Unmarshal([]byte(q.Get("target")), &ps)
			x := d.files[ps[0]]
			if x == nil {
				js(w, map[string]any{"errno": 12, "info": []any{map[string]any{"errno": -9, "path": ps[0]}}})
				return
			}
			if strings.Contains(r.URL.RawQuery, "dlna") {
				t.Error("不能用投屏的地址（绕过限速）")
			}
			m := map[string]any{"errno": 0, "fs_id": x.id, "path": ps[0], "size": x.size}
			if q.Get("dlink") == "1" {
				m["dlink"] = f.srv.URL + "/dlink/333"
				if hasCookie(r, "MIXED", "1") || d.badSigns > 0 { // 和真的百度一样：试过直接下载的会话里，签出来的地址是坏的
					m["dlink"] = f.srv.URL + "/dlink/sign-error"
					d.badSigns--
				}
				d.lastDlink = ps[0]
			}
			js(w, map[string]any{"errno": 0, "info": []any{m}})
			return
		case "/api/search":
			if own() {
				list := []any{}
				for p, x := range d.files {
					if strings.HasSuffix(p, "/"+q.Get("key")) {
						list = append(list, map[string]any{"fs_id": x.id, "path": p, "size": x.size})
					}
				}
				js(w, map[string]any{"errno": 0, "list": list})
			}
			return
		case "/api/filemanager":
			if own() {
				var ps []string
				_ = json.Unmarshal([]byte(r.PostForm.Get("filelist")), &ps)
				for _, p := range ps {
					if d.beforeDelete != nil {
						d.beforeDelete(p)
					}
					delete(d.files, p)
				}
				js(w, map[string]any{"errno": 0, "taskid": 1})
			}
			return
		}
		old.ServeHTTP(w, r)
	})
	store, _ := account.Open(filepath.Join(t.TempDir(), "a.dat"), nil)
	_ = store.Put(account.Account{Provider: share.Baidu, UID: "1100861949715", Cookies: map[string]string{"BDUSS": "REAL", "STOKEN": "PAN_STOKEN"}})
	return d, NewResolver(f.srv.Client(), store), store
}

func task(size int64, uk string) json.RawMessage {
	b, _ := json.Marshal(taskSource{Surl: "1xyz", Pwd: "abcd", ShareID: "111", UK: uk, FsID: "333", Size: size, Name: "测试.bin"})
	return b
}

func temp(t *testing.T, raw json.RawMessage) taskSource {
	t.Helper()
	var ts taskSource
	if err := json.Unmarshal(raw, &ts); err != nil {
		t.Fatal(err)
	}
	return ts
}

// 非会员的大文件：转存到自己网盘，暂停后复用，完成后保留副本。
func TestBigFileViaDrive(t *testing.T) {
	d, r, _ := newFakeDrive(t)
	d.mode = "client"
	d.files["/我的资料.zip"] = &dfile{7, 5, 0}
	var phases []string
	ctx := engine.WithPhaseReporter(context.Background(), func(s string) { phases = append(phases, s) })
	src, err := r.Resolve(ctx, task(d.size, "222"), false)
	if err != nil {
		t.Fatal(err)
	}
	ts := temp(t, src.Persist)
	if ts.TempPath != tempDir+"/测试.bin" || ts.TempFsID != "1001" || src.MaxConns != 1 || src.Size != d.size || src.URL != d.srv.URL+"/real/file" {
		t.Fatalf("来源不对：%+v %+v", ts, src)
	}
	if len(phases) == 0 || !strings.Contains(phases[0], "转存") || !strings.Contains(phases[0], "手动核对") || !d.dirs[tempDir] || len(d.dirs) != 1 {
		t.Fatalf("阶段 %v，文件夹 %v", phases, d.dirs)
	}
	// 继续下：接着用同一个临时文件
	if _, err := r.Resolve(ctx, src.Persist, true); err != nil || d.count("/share/transfer") != 1 || d.lastDlink != ts.TempPath {
		t.Fatalf("继续时不该重新转存：%v，转存 %d 次", err, d.count("/share/transfer"))
	}
	if r.StagedBytes() != 0 || r.space.Busy() != 0 {
		t.Fatal("恢复下载不能将保留的副本登记为即将释放")
	}
	before, copyFile, neighbor := len(d.calls), d.files[ts.TempPath], d.files["/我的资料.zip"]
	for range 2 {
		if err := r.Finish(ctx, src.Persist); !errors.Is(err, staging.ErrRetained) {
			t.Fatalf("需提示副本保留：%v", err)
		}
	}
	if len(d.files) != 2 || d.files[ts.TempPath] != copyFile || d.files["/我的资料.zip"] != neighbor || len(d.calls) != before {
		t.Fatal("完成后不应再请求网盘，原件和临时副本应保留")
	}
	// 临时文件被用户删了：重新转存一次；第二次不会再建一个带编号的文件夹
	delete(d.files, ts.TempPath)
	src, err = r.Resolve(ctx, src.Persist, false)
	if err != nil || temp(t, src.Persist).TempFsID != "1002" || len(d.dirs) != 1 {
		t.Fatalf("临时文件没了应该重新转存：%v %v", err, d.dirs)
	}
}

// 地址偶尔签坏了：换一个会话再取一次
func TestBadSignRetried(t *testing.T) {
	d, r, _ := newFakeDrive(t)
	d.mode, d.badSigns = "client", 1
	if _, err := r.Resolve(context.Background(), task(d.size, "222"), false); err != nil {
		t.Fatal(err)
	}
	d.badSigns = 9
	src, err := r.Resolve(context.Background(), task(d.size, "222"), false)
	if err == nil || src == nil || temp(t, src.Persist).TempPath == "" {
		t.Fatal("一直拿不到地址：要报错，也要记下临时文件，方便重试时继续使用：", err)
	}
}

// 试过一次就知道多大的百度不给：更大的直接转存，小的还是先试直接下
func TestRefusedSizeRemembered(t *testing.T) {
	d, r, _ := newFakeDrive(t)
	ctx := context.Background()
	d.mode = "client"
	if _, err := r.Resolve(ctx, task(d.size, "222"), false); err != nil {
		t.Fatal(err)
	}
	if _, err := r.Resolve(ctx, task(d.size+1, "222"), false); err != nil || d.count("sharedownload") != 1 {
		t.Fatalf("%v，试了 %d 次", err, d.count("sharedownload"))
	}
	d.mode = ""
	src, err := r.Resolve(ctx, task(d.size-1, "222"), false)
	if err != nil || len(src.Persist) != 0 || d.count("sharedownload") != 2 || d.count("/share/transfer") != 2 {
		t.Fatalf("小文件应该直接下：%v %+v", err, src)
	}
}

// 自己的分享：直接下原文件，下完绝对不能删
func TestOwnShare(t *testing.T) {
	d, r, _ := newFakeDrive(t)
	d.mode = "client"
	ctx := context.Background()
	d.files["/别的/测试.bin"] = &dfile{444, 1, 0} // 同名的别的文件
	d.files["/视频/测试.bin"] = &dfile{333, d.size, 0}
	raw := task(d.size, "1100861949715")
	src, err := r.Resolve(ctx, raw, false)
	if err != nil || d.lastDlink != "/视频/测试.bin" || len(src.Persist) != 0 || d.count("/share/transfer") != 0 {
		t.Fatalf("自己的分享：%v 下的是 %s", err, d.lastDlink)
	}
	if err := r.Finish(ctx, raw); err != nil || len(d.files) != 2 {
		t.Fatalf("原文件被删了：%v %v", err, d.files)
	}
	delete(d.files, "/视频/测试.bin")
	if _, err := r.Resolve(ctx, raw, false); !engine.IsPermanent(err) || !strings.Contains(err.Error(), "自己的分享") {
		t.Fatal(err)
	}
}

// 空间不够时说明差多少，不能承诺会自动清理。
func TestDriveFull(t *testing.T) {
	d, r, _ := newFakeDrive(t)
	d.mode = "client"
	ctx := context.Background()
	d.files["/电影.mkv"] = &dfile{1, 18 << 30, 0}
	_, err := r.Resolve(ctx, task(5<<30, "222"), false)
	for _, want := range []string{"百度网盘剩余空间不足", "这个文件 5.00 GB", "只剩 2.00 GB", "腾出至少 3.00 GB", "核对"} {
		if !engine.IsPermanent(err) || !strings.Contains(fmt.Sprint(err), want) {
			t.Fatalf("应该说明「%s」：%v", want, err)
		}
	}
	if _, err := r.Resolve(ctx, task(30<<30, "222"), false); err == nil || !strings.Contains(err.Error(), "总容量（20.00 GB）还大") {
		t.Fatal(err)
	}
	if d.count("/share/transfer") != 0 {
		t.Fatal("空间不够就不该去转存")
	}
	d.dirs[tempDir] = true
	d.files[tempDir+"/暂停的.mkv"] = &dfile{2, 1 << 30, 0}
	if _, err := r.Resolve(ctx, task(5<<30, "222"), false); err == nil || strings.Contains(err.Error(), "自动删") || strings.Contains(err.Error(), "没下完的任务") {
		t.Fatal(err)
	}
}

// 放不下第二个时即刻提示；下载完成不会腾出网盘空间，用户手动清理后才能重试。
func TestBigFilesRequireManualSpace(t *testing.T) {
	d, r, _ := newFakeDrive(t)
	d.mode = "client"
	d.size = 15 << 30
	ctx, stop := context.WithCancel(context.Background())
	defer stop()
	first, err := r.Resolve(ctx, task(d.size, "222"), false)
	if err != nil {
		t.Fatal(err)
	}
	ts := temp(t, first.Persist)
	if r.space.Busy() != 0 || r.StagedBytes() != 0 {
		t.Error("转存的副本不能登记为即将释放")
	}
	ctx2, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	if _, err := r.Resolve(ctx2, task(d.size, "222"), false); !engine.IsPermanent(err) || !strings.Contains(err.Error(), "空间不足") {
		t.Fatalf("不应等待其他下载结束：%v", err)
	}
	if err := r.Finish(ctx, first.Persist); !errors.Is(err, staging.ErrRetained) || d.files[ts.TempPath] == nil {
		t.Fatalf("不应自动清理第一个副本：%v", err)
	}
	if _, err := r.Resolve(ctx2, task(d.size, "222"), false); !engine.IsPermanent(err) || !strings.Contains(err.Error(), "空间不足") {
		t.Fatalf("完成后仍然没有空间：%v", err)
	}
	delete(d.files, ts.TempPath)
	next, err := r.Resolve(ctx2, task(d.size, "222"), false)
	if err != nil || temp(t, next.Persist).TempFsID == ts.TempFsID || len(d.files) != 1 || d.count("/share/transfer") != 2 {
		t.Fatalf("手动腾出空间后应能正常转存：%v", err)
	}
}

// 百度要验证码时先试转存（不用输验证码）；转存不了才弹验证码
func TestCaptchaAvoided(t *testing.T) {
	d, r, _ := newFakeDrive(t)
	d.mode = "captcha"
	asked := 0
	ctx := engine.WithCaptchaHandler(context.Background(), func(context.Context, engine.Captcha) (string, error) { asked++; return "abcd", nil })
	src, err := r.Resolve(ctx, task(d.size, "222"), false)
	if err != nil || asked != 0 || temp(t, src.Persist).TempPath == "" {
		t.Fatalf("%v，问了 %d 次验证码", err, asked)
	}
	d.transfer = 9013
	_, err = r.Resolve(ctx, task(d.size, "222"), false)
	if d.count("getcaptcha") == 0 {
		t.Fatalf("转存不了应该改成输验证码：%v", err)
	}
}

func TestTransferErrors(t *testing.T) {
	d, r, _ := newFakeDrive(t)
	d.mode = "client"
	ctx := context.Background()
	for code, c := range map[int]struct {
		want      string
		permanent bool
	}{115: {"分享不存在", true}, 9013: {"太频繁", false}, 777: {"转存出错（错误码 777）", false}, -6: {"登录", true}} {
		d.transfer = code
		_, err := r.Resolve(ctx, task(d.size, "222"), false)
		if err == nil || !strings.Contains(err.Error(), c.want) || engine.IsPermanent(err) != c.permanent {
			t.Errorf("%d：%v", code, err)
		}
	}
	// 临时文件夹被用户删了：重建一个再转存
	d.transfer = 0
	if _, err := r.Resolve(ctx, task(d.size, "222"), false); err != nil {
		t.Fatal(err)
	}
	d.mu.Lock()
	d.dirs, d.files = map[string]bool{}, map[string]*dfile{}
	d.mu.Unlock()
	if _, err := r.Resolve(ctx, task(d.size, "222"), false); err != nil || !d.dirs[tempDir] {
		t.Fatal("文件夹没了应该重建：", err)
	}
}

// 旧记录、缺失归属信息和目录外的文件一律不能按路径清理。
func TestFinishLeavesLegacyFiles(t *testing.T) {
	d, r, _ := newFakeDrive(t)
	ctx := context.Background()
	d.dirs[tempDir] = true
	d.files["/重要.zip"] = &dfile{5, 1, 0}
	d.files[tempDir+"/a.bin"] = &dfile{6, 1, 0}
	for _, ts := range []taskSource{
		{TempPath: "/重要.zip", TempFsID: "5"},
		{TempPath: tempDir + "/../重要.zip", TempFsID: "5"},
		{TempPath: tempDir + "/a.bin", TempFsID: "999"},
		{TempPath: tempDir + "/a.bin", TempFsID: "6"},
		{TempPath: tempDir + "/a.bin"},
		{},
	} {
		raw, _ := json.Marshal(ts)
		_ = r.Finish(ctx, raw)
	}
	if len(d.files) != 2 || d.count("filemanager") != 0 {
		t.Fatal("删了不该删的：", d.files)
	}
}

func TestFinishPreservesReplacementAfterMeta(t *testing.T) {
	d, r, _ := newFakeDrive(t)
	d.mode = "client"
	ctx := context.Background()
	src, err := r.Resolve(ctx, task(d.size, "222"), false)
	if err != nil {
		t.Fatal(err)
	}
	ts := temp(t, src.Persist)
	original := d.files[ts.TempPath]
	if original == nil || fmt.Sprint(original.id) != ts.TempFsID {
		t.Fatal("未创建本任务的副本")
	}
	neighbor := &dfile{77, original.size, original.mtime}
	replacement := &dfile{78, original.size, original.mtime}
	moved := tempDir + "/已移开的副本.bin"
	const other = tempDir + "/别的任务.bin"
	d.files[other] = neighbor
	checks := d.count("filemetas")
	d.beforeDelete = func(path string) {
		if path == ts.TempPath {
			// 此时客户端已核对完 fsid，删除请求只有路径。新文件大小和修改时间也一样。
			d.files[moved], d.files[path] = d.files[path], replacement
		}
	}
	err = r.Finish(ctx, src.Persist)
	if d.files[other] != neighbor {
		t.Fatal("邻居被改动")
	}
	if d.files[moved] != nil {
		if d.files[moved] != original || d.files[ts.TempPath] != replacement {
			t.Fatalf("核对编号后换入的同名文件被误删：核对 %d 次，按路径删除 %d 次，Finish 返回 %v",
				d.count("filemetas")-checks, d.count("filemanager"), err)
		}
	} else if d.files[ts.TempPath] != original {
		t.Fatal("原副本被改动")
	}
	if !errors.Is(err, staging.ErrRetained) || d.count("filemanager") != 0 {
		t.Fatalf("必须保留并提示手动核对，禁止按路径删除：%v", err)
	}
}

func TestResumePreservesSameNameReplacement(t *testing.T) {
	d, r, _ := newFakeDrive(t)
	d.mode = "client"
	ctx := context.Background()
	first, err := r.Resolve(ctx, task(d.size, "222"), false)
	if err != nil {
		t.Fatal(err)
	}
	old := temp(t, first.Persist)
	copyFile := d.files[old.TempPath]
	replacement := &dfile{79, copyFile.size, copyFile.mtime}
	const moved = tempDir + "/其他设备移走的副本.bin"
	d.files[moved], d.files[old.TempPath] = copyFile, replacement
	second, err := r.Resolve(ctx, first.Persist, true)
	if err != nil {
		t.Fatal(err)
	}
	next := temp(t, second.Persist)
	if next.TempPath == old.TempPath || next.TempFsID == old.TempFsID || d.lastDlink != next.TempPath {
		t.Fatalf("续传不能误用换入的同名文件：%+v", next)
	}
	for _, raw := range []json.RawMessage{first.Persist, second.Persist} {
		if err := r.Finish(ctx, raw); !errors.Is(err, staging.ErrRetained) {
			t.Fatal("应提示核对保留的副本", err)
		}
	}
	if d.count("filemanager") != 0 || d.files[moved] != copyFile || d.files[old.TempPath] != replacement || d.files[next.TempPath] == nil {
		t.Fatal("续传或善后改动了网盘里的其他文件")
	}
}

func TestRetainedCopyDoesNotBlockQueue(t *testing.T) {
	d, r, _ := newFakeDrive(t)
	d.mode = "client"
	d.size = 15 << 30 // 仅模拟额度；传输内容仍为小样本。
	src, err := r.Resolve(context.Background(), task(d.size, "222"), false)
	if err != nil {
		t.Fatal(err)
	}
	ts := temp(t, src.Persist)
	// 即便旧版本也会因为大小不符保留这份文件。不能误认为等待即可腾出空间。
	d.files[ts.TempPath].size++
	if err := r.Finish(context.Background(), src.Persist); !errors.Is(err, staging.ErrRetained) {
		t.Fatalf("需保留并说明：%v", err)
	}
	if busy := r.StagedBytes(); busy != 0 {
		t.Errorf("保留的副本不能计入下完会释放的空间，实际 %d", busy)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	_, err = r.Resolve(ctx, task(d.size, "222"), false)
	if !engine.IsPermanent(err) || !strings.Contains(err.Error(), "空间不足") {
		t.Fatalf("应提示空间不足，不能一直等待：%v", err)
	}
	if d.count("/share/transfer") != 1 || d.files[ts.TempPath] == nil || d.count("filemanager") != 0 {
		t.Fatal("空间不足时不应重复转存或按路径清理")
	}
}

func TestFinishPreservesCopiesAcrossAccounts(t *testing.T) {
	d, r, store := newFakeDrive(t)
	d.mode = "client"
	ctx := context.Background()
	src, err := r.Resolve(ctx, task(d.size, "222"), false)
	if err != nil {
		t.Fatal(err)
	}
	ts := temp(t, src.Persist)
	acc, _ := store.Get(share.Baidu)
	store.SetExpired(acc)
	if err := r.Finish(ctx, src.Persist); !errors.Is(err, staging.ErrRetained) || d.count("filemanager") != 0 {
		t.Error("已失效的登录不应发起清理")
	}
	acc.UID = "2"
	_ = store.Put(acc)
	if err := r.Finish(ctx, src.Persist); !errors.Is(err, staging.ErrRetained) || d.files[ts.TempPath] == nil || d.count("filemanager") != 0 {
		t.Fatal("更换账号后不可按同名同编号删除")
	}
}

func TestSweep(t *testing.T) {
	d, r, store := newFakeDrive(t)
	ctx := context.Background()
	if err := r.Sweep(ctx, nil); err != nil || d.count("create") != 0 {
		t.Fatal("没有临时文件夹时什么都不用做：", err)
	}
	d.dirs[tempDir] = true
	old := time.Now().Add(-48 * time.Hour).Unix()
	d.files["/旧的.zip"] = &dfile{1, 1, old}
	d.files[tempDir+"/在用.bin"] = &dfile{2, 1, old}
	d.files[tempDir+"/刚存的.bin"] = &dfile{3, 1, time.Now().Unix()}
	d.files[tempDir+"/残留.bin"] = &dfile{4, 1, old}
	d.files[tempDir+"/未知.bin"] = &dfile{5, 1, 0}
	raw, _ := json.Marshal(taskSource{TempPath: tempDir + "/在用.bin", TempFsID: "2"})
	if err := r.Sweep(ctx, []json.RawMessage{raw}); err != nil {
		t.Fatal(err)
	}
	var left []string
	for p := range d.files {
		left = append(left, strings.TrimPrefix(p, tempDir))
	}
	slices.Sort(left)
	if strings.Join(left, " ") != "/刚存的.bin /在用.bin /旧的.zip /未知.bin /残留.bin" || d.count("filemanager") != 0 {
		t.Fatal(left)
	}
	_ = store.Delete(share.Baidu)
	if err := r.Sweep(ctx, nil); err != nil {
		t.Fatal("没登录时不该报错：", err)
	}
	if err := r.Finish(ctx, raw); !errors.Is(err, staging.ErrRetained) {
		t.Fatal("没登录时也应提示保留，不重试按路径删除")
	}
	_ = bytes.MinRead
}

// 下载前的提醒：谁要先转存、还剩多少空间
func TestStage(t *testing.T) {
	d, _, store := newFakeDrive(t)
	d.files["/电影.mkv"] = &dfile{7, 5 << 30, 0}
	ctx := context.Background()
	p := New(d.srv.Client(), store)
	st, err := (&session{p: p, uk: "222"}).Stage(ctx)
	if err != nil || !st.Need || st.Free != 15<<30 || st.Total != 20<<30 || st.Min != directMax || st.Busy != 0 {
		t.Fatalf("%+v %v", st, err)
	}
	if text, _ := st.Note([]int64{10 << 30, 10 << 30}, 0); !strings.Contains(text, "手动核对") || strings.Contains(text, "自动删") || strings.Contains(text, "清空回收站") {
		t.Fatalf("批量下载提醒不正确：%s", text)
	}
	if text, warn := st.Note([]int64{16 << 30}, 0); !warn || !strings.Contains(text, "核对并清理") {
		t.Fatalf("剩余空间不足时要提醒手动核对：%s", text)
	}
	if st, err = (&session{p: p, uk: "1100861949715"}).Stage(ctx); err != nil || st.Need || st.Slow == "" {
		t.Fatalf("自己的分享不用转存，但也限速：%+v %v", st, err)
	}
	acc, _ := store.Get(share.Baidu)
	acc.IsVIP = true
	_ = store.Put(acc)
	if st, err = (&session{p: p, uk: "222"}).Stage(ctx); err != nil || st.Need || st.Drive != "" {
		t.Fatalf("会员能直接下，不用提醒：%+v %v", st, err)
	}
	acc.IsVIP, acc.Cookies = false, map[string]string{"BDUSS": "过期了"}
	_ = store.Put(acc)
	if st, err = (&session{p: p, uk: "222"}).Stage(ctx); err == nil || !st.Need || st.Free != -1 {
		t.Fatalf("查不到空间也要说明会转存：%+v %v", st, err)
	}
}
