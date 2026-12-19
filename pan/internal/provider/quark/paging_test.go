package quark

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	"pandl/internal/share"
)

// 在内存中模拟分享接口。每次换取的令牌不同；同名文件只能按分享、父目录和 fid 区分。
// 验证转存请求后返回“自己的分享”，不产生副本，不接触真实网盘。
type pagingAPI struct {
	list   func(dir string, page int) ([]shareItem, int)
	tokens atomic.Int32
	pages  atomic.Int32
	saves  atomic.Int32
	expire bool
}

func (a *pagingAPI) RoundTrip(req *http.Request) (*http.Response, error) {
	if err := req.Context().Err(); err != nil {
		return nil, err
	}
	rec := httptest.NewRecorder()
	cookie := req.Header.Get("Cookie")
	q := req.URL.Query()
	switch {
	case strings.HasSuffix(req.URL.Path, "/sharepage/token"):
		var b map[string]string
		if err := json.NewDecoder(req.Body).Decode(&b); err != nil {
			return nil, err
		}
		token := fmt.Sprintf("%s/%s/%d", b["pwd_id"], cookie, a.tokens.Add(1))
		json.NewEncoder(rec).Encode(map[string]any{"data": map[string]string{"stoken": token}})
	case strings.HasSuffix(req.URL.Path, "/sharepage/detail"):
		a.pages.Add(1)
		parent, token := q.Get("pdir_fid"), q.Get("stoken")
		page, _ := strconv.Atoi(q.Get("_page"))
		if page < 1 || !strings.HasPrefix(token, q.Get("pwd_id")+"/"+cookie+"/") {
			return nil, errors.New("使用了其它分享或登录的令牌")
		}
		items, total := a.list(parent, page)
		if total < 0 {
			fmt.Fprint(rec, `{"code":400,"message":"无此页"}`)
			break
		}
		for i, it := range items {
			if !it.Dir && it.ShareToken != "missing" {
				items[i].ShareToken = token + "/" + parent + "/" + it.FID
			} else {
				items[i].ShareToken = ""
			}
		}
		result := map[string]any{"data": map[string]any{"list": items}}
		if total > 0 {
			result["metadata"] = map[string]int{"_total": total}
		}
		json.NewEncoder(rec).Encode(result)
	case strings.HasSuffix(req.URL.Path, "/sharepage/save"):
		a.saves.Add(1)
		var b struct {
			Share string   `json:"pwd_id"`
			Dir   string   `json:"pdir_fid"`
			Token string   `json:"stoken"`
			IDs   []string `json:"fid_list"`
			Keys  []string `json:"fid_token_list"`
		}
		if err := json.NewDecoder(req.Body).Decode(&b); err != nil {
			return nil, err
		}
		if !strings.HasPrefix(b.Token, b.Share+"/"+cookie+"/") || len(b.IDs) != 1 || len(b.Keys) != 1 ||
			b.Keys[0] != b.Token+"/"+b.Dir+"/"+b.IDs[0] {
			return nil, errors.New("文件或转存令牌不匹配")
		}
		if a.expire {
			fmt.Fprint(rec, `{"code":41020,"message":"文件令牌失效"}`)
		} else {
			fmt.Fprint(rec, `{"code":41017}`)
		}
	default:
		return nil, errors.New("非预期的接口请求")
	}
	return rec.Result(), nil
}

func numberedFiles(lo, hi int) []shareItem {
	var items []shareItem
	for i := lo; i <= hi; i++ {
		items = append(items, shareItem{FID: strconv.Itoa(i), Name: "同名.bin", Size: 8})
	}
	return items
}

func (a *pagingAPI) open(t *testing.T) (share.Session, *Resolver) {
	t.Helper()
	client := &http.Client{Transport: a}
	s, err := New(client, nil).Open(context.Background(), share.Link{ID: "share"}, "")
	if err != nil {
		t.Fatal(err)
	}
	return s, NewResolver(client, nil)
}

func pageSource(t *testing.T, s share.Session, e share.Entry) taskSource {
	t.Helper()
	raw, err := s.TaskSource(e)
	if err != nil {
		t.Fatal(err)
	}
	var ts taskSource
	if err = json.Unmarshal(raw, &ts); err != nil {
		t.Fatal(err)
	}
	return ts
}

func TestPageTokenBoundaries(t *testing.T) {
	for _, total := range []int{9901, 0} {
		t.Run(fmt.Sprint(total), func(t *testing.T) {
			a := &pagingAPI{list: func(dir string, page int) ([]shareItem, int) {
				switch dir {
				case "0":
					return []shareItem{{FID: "D", Name: "一", Dir: true}}, 1
				case "D":
					return []shareItem{{FID: "S", Name: "二", Dir: true}}, 1
				case "S":
					return numberedFiles((page-1)*100+1, min(page*100, 9901)), total
				}
				return nil, 0
			}}
			s, r := a.open(t)
			ctx := context.Background()
			var files []share.Entry
			for _, dir := range []string{"", "D", "S"} {
				var err error
				files, err = s.List(ctx, dir)
				if err != nil {
					t.Fatal(err)
				}
			}
			if len(files) != 9901 || files[9900].Path != "一/二/同名.bin" || a.pages.Load() != 102 {
				t.Fatalf("多层列表缺项或页数不对：%d 项，%d 页", len(files), a.pages.Load())
			}
			for _, n := range []int{1, 101, 9900, 9901} {
				ts := pageSource(t, s, files[n-1])
				a.pages.Store(0)
				_, err := r.save(ctx, &ts, "actor", "target")
				if !errors.Is(err, errOwnShare) || ts.FID != strconv.Itoa(n) || ts.PdirFID != "S" || a.pages.Load() != 1 {
					t.Errorf("第 %d 项查了 %d 页，结果 %v", n, a.pages.Load(), err)
				}
			}
			// 旧任务没有页码也不能丢失最后一项。
			ts := taskSource{PwdID: "share", FID: "9901", PdirFID: "S"}
			a.pages.Store(0)
			if _, err := r.save(ctx, &ts, "actor", "target"); !errors.Is(err, errOwnShare) || a.pages.Load() != 100 {
				t.Errorf("旧任务第 9901 项查了 %d 页，结果 %v", a.pages.Load(), err)
			}
		})
	}
}

func TestPageTokenBatch(t *testing.T) {
	a := &pagingAPI{list: func(_ string, page int) ([]shareItem, int) {
		return numberedFiles((page-1)*100+1, page*100), 10000
	}}
	s, r := a.open(t)
	files, err := s.List(context.Background(), "")
	if err != nil || len(files) != 10000 {
		t.Fatalf("读取目录失败：%d 项，%v", len(files), err)
	}
	a.pages.Store(0)
	var tasks [1000]taskSource
	for i := range tasks {
		tasks[i] = pageSource(t, s, files[i*10+9])
	}
	var failures atomic.Int32
	var workers sync.WaitGroup
	for k := range 4 {
		workers.Go(func() {
			for i := k; i < len(tasks); i += 4 {
				_, err := r.save(context.Background(), &tasks[i], fmt.Sprint(k), "target")
				if !errors.Is(err, errOwnShare) || tasks[i].FID != strconv.Itoa(i*10+10) {
					failures.Add(1)
				}
			}
		})
	}
	workers.Wait()
	t.Logf("1000 个任务查了 %d 页，失败 %d 个", a.pages.Load(), failures.Load())
	if failures.Load() != 0 || a.pages.Load() != 1000 || a.tokens.Load() != 1001 || a.saves.Load() != 1000 {
		t.Fatalf("令牌请求 %d 次，转存请求 %d 次", a.tokens.Load(), a.saves.Load())
	}
}

// 页数防护应只约束未知的尾部，不应在 100 页之后再造一个 1000 页盲区。
func TestLargeSharePageHint(t *testing.T) {
	const count = 100001
	a := &pagingAPI{list: func(_ string, page int) ([]shareItem, int) {
		if page != 1001 {
			return nil, -1
		}
		return numberedFiles(count, count), count
	}}
	_, r := a.open(t)
	ts := taskSource{PwdID: "share", PdirFID: "0", FID: "100001", Size: 8, Name: "同名.bin", Page: 1001}
	if _, err := r.prepareShare(context.Background(), &ts, "A"); err != nil || a.pages.Load() != 1 {
		t.Fatalf("不能跳过有效页码，读了 %d 页：%v", a.pages.Load(), err)
	}
}
func TestPageSizeDisappears(t *testing.T) {
	a := &pagingAPI{list: func(_ string, _ int) ([]shareItem, int) {
		return []shareItem{{FID: "1", Name: "同名.bin", Size: 0}}, 1
	}}
	_, r := a.open(t)
	ts := taskSource{PwdID: "share", FID: "1", Name: "同名.bin", Size: 8}
	if _, err := r.prepareShare(context.Background(), &ts, "A"); !errors.Is(err, errDirectoryChanged) {
		t.Fatalf("文件变为空，不能继续取链或转存：%v", err)
	}
}
func TestPageTokenChanges(t *testing.T) {
	ctx := context.Background()
	a := &pagingAPI{list: func(_ string, page int) ([]shareItem, int) {
		return numberedFiles((page-1)*100+1, min(page*100, 201)), 201
	}}
	s, r := a.open(t)
	files, err := s.List(ctx, "")
	if err != nil || len(files) != 201 {
		t.Fatalf("读取目录失败：%v", err)
	}
	ts := pageSource(t, s, files[200])
	old := ts
	// 页码变动，原位置变成另一个同名文件。
	a.list = func(_ string, page int) ([]shareItem, int) {
		return numberedFiles((page-1)*100+201, min(page*100+200, 401)), 201
	}
	if _, err := r.save(ctx, &ts, "A", "target"); !errors.Is(err, errOwnShare) || ts.FID != "201" {
		t.Fatalf("换页后没找到原件：%v", err)
	}
	a.expire = true
	if _, err := r.save(ctx, &ts, "B", "target"); err == nil || !strings.Contains(err.Error(), "41020") || a.saves.Load() != 2 {
		t.Fatalf("令牌失效不能拿旧令牌重复转存：%v", err)
	}
	a.expire = false
	// 原来的末页整个消失，接口不返回空列表而是直接报错。
	a.list = func(_ string, page int) ([]shareItem, int) {
		if page > 1 {
			return nil, -1
		}
		return numberedFiles(201, 201), 1
	}
	if _, err := r.save(ctx, &old, "B", "target"); !errors.Is(err, errOwnShare) {
		t.Errorf("末页消失后没有回查原文件：%v", err)
	}
	before := a.saves.Load()
	for _, item := range []shareItem{
		{FID: "401", Name: ts.Name, Size: ts.Size},
		{FID: ts.FID, Name: ts.Name, Dir: true},
		{FID: ts.FID, Name: ts.Name, ShareToken: "missing"},
		{FID: ts.FID, Name: ts.Name, Size: ts.Size + 1},
		{FID: ts.FID, Name: "已变化.bin", Size: ts.Size},
	} {
		a.list = func(_ string, _ int) ([]shareItem, int) { return []shareItem{item}, 1 }
		if _, err := r.save(ctx, &ts, "A", "target"); err == nil || a.saves.Load() != before {
			t.Errorf("目标消失、变为文件夹或缺令牌时仍发起转存：%+v，%v", item, err)
		}
	}
}

func TestListPageTotals(t *testing.T) {
	for _, tc := range []struct {
		name        string
		first, last int
		entries     int
		pages       int32
		wantError   bool
	}{
		{"missing_first", 0, 250, 250, 3, false},
		{"missing_last", 250, 0, 250, 3, false},
		{"exact_unknown", 0, 0, 200, 3, false},
		{"changed", 250, 251, 250, 3, true},
		{"missing_items", 250, 250, 249, 3, true},
		{"absurd", 1 << 30, 0, 1, 1, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			a := &pagingAPI{list: func(_ string, page int) ([]shareItem, int) {
				total := tc.last
				if page == 1 {
					total = tc.first
				}
				return numberedFiles((page-1)*100+1, min(page*100, tc.entries)), total
			}}
			s, _ := a.open(t)
			got, err := s.List(context.Background(), "")
			if tc.wantError {
				if err == nil || len(got) != 0 || a.pages.Load() > tc.pages {
					t.Fatalf("不可提交不完整结果：%d 项，%d 页，%v", len(got), a.pages.Load(), err)
				}
			} else if err != nil || len(got) != tc.entries || a.pages.Load() != tc.pages {
				t.Fatalf("末页读取有误：%d 项，%d 页，%v", len(got), a.pages.Load(), err)
			}
		})
	}
}

func TestListOverlappingPages(t *testing.T) {
	a := &pagingAPI{list: func(_ string, page int) ([]shareItem, int) {
		switch page {
		case 1:
			return numberedFiles(1, 100), 200
		case 2:
			return numberedFiles(100, 199), 200
		}
		return numberedFiles(200, 200), 0
	}}
	s, _ := a.open(t)
	files, err := s.List(context.Background(), "")
	if err != nil || len(files) != 200 || a.pages.Load() != 3 {
		t.Fatalf("相邻页重复，实际 %d 项，读了 %d 页：%v", len(files), a.pages.Load(), err)
	}
	for i, e := range files {
		if e.ID != strconv.Itoa(i+1) {
			t.Fatalf("第 %d 项是 %s", i+1, e.ID)
		}
	}
}

func TestListPreviewSubfolder(t *testing.T) {
	a := &pagingAPI{list: func(dir string, page int) ([]shareItem, int) {
		if dir == "D" {
			return numberedFiles(201, 201), 1
		}
		if page == 1 {
			return append([]shareItem{{FID: "D", Name: "子目录", Dir: true}}, numberedFiles(1, 99)...), 101
		}
		return numberedFiles(100, 100), 101
	}}
	s, _ := a.open(t)
	opened := false
	ctx := share.WithListProgress(context.Background(), func(_, _ int, first []share.Entry) {
		if len(first) == 0 {
			return
		}
		child, err := s.List(context.Background(), first[0].ID)
		if err != nil || len(child) != 1 || child[0].Path != "子目录/同名.bin" {
			t.Fatalf("预览期间无法读取子目录：%v，%v", child, err)
		}
		opened = true
	})
	if _, err := s.List(ctx, ""); err != nil || !opened {
		t.Fatalf("未正确展开预览：%v", err)
	}
}

func TestListRepeatedFullPage(t *testing.T) {
	a := &pagingAPI{list: func(_ string, page int) ([]shareItem, int) {
		if page > 4 { // 让旧实现也能结束
			return nil, 0
		}
		return numberedFiles(1, 100), 0
	}}
	s, r := a.open(t)
	if _, err := s.List(context.Background(), ""); err == nil || a.pages.Load() > 2 {
		t.Errorf("无总数，连续返回整页重复内容仍继续：%d 页，%v", a.pages.Load(), err)
	}
	a.pages.Store(0)
	if _, err := r.save(context.Background(), &taskSource{PwdID: "share", FID: "unknown"}, "A", "target"); err == nil || a.pages.Load() > 2 {
		t.Errorf("查找无进展仍反复读取：%d 页，%v", a.pages.Load(), err)
	}
}
