package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"strings"
	"testing"
)

// 模拟暂不读输入，恢复时同时收到原请求、取消和下一条独立指令。
func TestCancelBeforeDispatch(t *testing.T) {
	var out bytes.Buffer
	hold := make(chan struct{})
	s := &server{out: &writer{w: bufio.NewWriter(&out)}, base: context.Background(), inflight: map[int64]context.CancelFunc{}, settingsDone: hold}
	s.handle(request{ID: 1, Method: "saveSettings"})
	s.handle(request{Method: "cancel", Params: json.RawMessage(`{"request":1}`)})
	s.handle(request{ID: 2, Method: "ping"})
	close(hold)
	s.wg.Wait()
	if len(s.inflight) != 0 || !strings.Contains(out.String(), `"error":"已取消"`) || !strings.Contains(out.String(), `"id":2,"result"`) {
		t.Fatalf("取消落在登记之前：%s", out.String())
	}
}

// 即使写管道在超时后才返回，也不能让旧指令在引擎恢复时执行。
func TestExpiredInput(t *testing.T) {
	var out bytes.Buffer
	s := &server{out: &writer{w: bufio.NewWriter(&out)}, base: context.Background(), inflight: map[int64]context.CancelFunc{}}
	var req request
	if err := json.Unmarshal([]byte(`{"id":1,"method":"ping","sendBy":1}`), &req); err != nil {
		t.Fatal(err)
	}
	s.handle(req)
	if !strings.Contains(out.String(), `"result":null`) || !strings.Contains(out.String(), "指令已过期") {
		t.Fatalf("超时指令不能执行：%s", out.String())
	}
}
