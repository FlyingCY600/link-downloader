package queue

import (
	"context"
	"encoding/json"
	"os"
	"testing"

	"pandl/internal/fsutil"
)

func TestQueuedSubmissionRequiresSavedReceipt(t *testing.T) {
	m := newManager(t, t.TempDir(), t.TempDir(), newRecorder(), nil)
	defer m.Close()
	m.mu.Lock()
	m.settings.MaxConcurrent = 0 // 所有名额占满，这批不会进入下载协程的存盘步骤。
	m.mu.Unlock()
	if err := os.Mkdir(m.tasksPath(), 0700); err != nil {
		t.Fatal(err)
	}
	build := func() []AddRequest {
		return []AddRequest{{Provider: "direct", Source: json.RawMessage(`{}`), Name: "sample"}}
	}
	_, _, _, err := m.Submit(context.Background(), "selection", "", build)
	if err == nil || len(m.List()) != 1 {
		t.Error("任务盘不可写时不能确认已保存，已接单的任务仍须可见")
	}
	if err := os.Remove(m.tasksPath()); err != nil {
		t.Fatal(err)
	}
	added, _, duplicate, err := m.Submit(context.Background(), "selection", "", build)
	if err != nil || len(added) != 0 || duplicate == "" || len(m.List()) != 1 {
		t.Fatal("恢复可写后重试不得新建一批")
	}
	if _, _, _, err := m.Submit(context.Background(), "other", "", build); err != nil {
		t.Fatal(err)
	}
	var disk struct{ Tasks []Task }
	if err := fsutil.ReadJSON(m.tasksPath(), &disk); err != nil || len(disk.Tasks) != 2 || disk.Tasks[0].BatchID != duplicate {
		t.Fatalf("收到确认后还未存好任务列表：%v", err)
	}
}
