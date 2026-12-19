package main

import (
	"bytes"
	"encoding/json"
	"os"
	"reflect"
	"strconv"
	"testing"

	"pandl/internal/config"
	"pandl/internal/core"
	"pandl/internal/provider/telegram"
	"pandl/internal/queue"
	"pandl/internal/share"
)

func TestProtocol(t *testing.T) {
	b, err := os.ReadFile("../../protocol.json")
	if err != nil {
		t.Fatal(err)
	}
	var spec struct {
		Methods []struct {
			Request request
			Reply   reply
		}
		Events []struct {
			Event string
			Data  json.RawMessage
		}
		Failure reply
	}
	strict := func(data []byte, dst any) {
		d := json.NewDecoder(bytes.NewReader(data))
		d.DisallowUnknownFields()
		if err := d.Decode(dst); err != nil {
			t.Fatal(err)
		}
	}
	strict(b, &spec)
	// 不执行样例中的写操作。按实际返回结构严格解码，未列出的方法成功时返回 null。
	results := map[string]any{
		"shutdown": new(bool), "ping": new(string), "debugStacks": new(string),
		"detect": &share.DetectResult{}, "openShare": &core.OpenResult{}, "listDir": &[]share.Entry{},
		"listTree": &core.TreeResult{}, "addShareTasks": &core.AddResult{},
		"downloadNote": new(string), "stageNote": &core.StageNote{},
		"accounts": &[]core.AccountView{}, "startQR": &core.QRView{}, "pollQR": &core.QRPoll{},
		"loginToken": &core.AccountView{}, "refreshAccount": &core.AccountView{},
		"listTasks": &[]queue.TaskView{}, "removeMany": &queue.RemovalReport{}, "retryFailed": new(int), "getSettings": &config.Settings{},
		"saveSettings": &config.Settings{}, "pendingCaptchas": &[]core.CaptchaView{},
		"tgStatus": &telegram.Status{}, "tgSetApi": &telegram.Status{}, "tgDetect": &[]telegram.Link{},
		"tgDialogs": &[]telegram.Dialog{}, "tgOpen": &telegram.OpenResult{}, "tgScan": &telegram.ScanResult{},
		"tgThumbs": &map[string]string{}, "tgDownload": &core.AddResult{},
	}
	for _, name := range []string{"tgLoginQR", "tgLoginState", "tgSendCode", "tgResendCode", "tgSignIn", "tgPassword"} {
		results[name] = &telegram.LoginState{}
	}
	seen := map[string]bool{}
	for _, pair := range spec.Methods {
		req := pair.Request
		if req.ID != pair.Reply.ID || req.ID == 0 || seen[req.Method] {
			t.Fatal(req.Method)
		}
		seen[req.Method] = true
		if req.Method != "shutdown" && methods[req.Method].run == nil {
			t.Errorf("missing method %s", req.Method)
		}
		var p params
		strict(req.Params, &p)
		obj := results[req.Method]
		if (pair.Reply.Result == nil) != (obj == nil) {
			t.Fatal(req.Method, "result")
		}
		if obj != nil {
			raw, err := json.Marshal(pair.Reply.Result)
			if err != nil {
				t.Fatal(err)
			}
			strict(raw, obj)
			if req.Method == "detect" && !reflect.DeepEqual(*obj.(*share.DetectResult), share.Detect(p.Text)) {
				t.Error("识别样例与实际引擎不同")
			}
			if req.Method == "tgThumbs" || req.Method == "tgDownload" {
				if len(p.IDs) == 0 {
					t.Fatal("Telegram 样例缺消息号")
				}
				for _, id := range p.IDs {
					if n, err := strconv.Atoi(id); err != nil || n <= 0 {
						t.Errorf("%s 消息号不对：%q", req.Method, id)
					}
					if req.Method == "tgThumbs" && (*obj.(*map[string]string))[id] == "" {
						t.Errorf("没有消息 %s 的缩略图", id)
					}
				}
				if req.Method == "tgDownload" {
					added := obj.(*core.AddResult).Added
					if len(added) != len(p.IDs) || added[0].Provider != telegram.ProviderID {
						t.Error("下载样例应生成 Telegram 任务")
					}
				}
			}
			delete(results, req.Method)
		}
	}
	if len(results) != 0 || len(seen) != len(methods)+1 || !seen["shutdown"] || spec.Failure.Code != "session_expired" {
		t.Fatal("incomplete samples")
	}
	types := map[string]any{
		"ready": &map[string]any{}, "tasks": &tasksChanged{}, "progress": &queue.Progress{},
		"addProgress": &core.AddProgress{}, "listProgress": &core.ListProgress{}, "tgScanProgress": &telegram.ScanProgress{},
		"fatal": new(string), "captcha": nil,
	}
	for _, e := range spec.Events {
		if e.Event == "ready" {
			var data struct {
				Cleanup queue.CleanupCounts `json:"cleanup"`
			}
			if json.Unmarshal(e.Data, &data) != nil || data.Cleanup.Pending != 1 || data.Cleanup.Retained != 2 {
				t.Error("两端的 ready 样例必须区分待重试和已保留的转存任务")
			}
		}
		obj, ok := types[e.Event]
		if !ok {
			t.Fatal(e.Event)
		}
		if obj != nil {
			strict(e.Data, obj)
		} else if len(e.Data) > 0 {
			t.Fatal("unexpected data")
		}
		delete(types, e.Event)
	}
	if len(types) != 0 {
		t.Fatal(types)
	}
}
