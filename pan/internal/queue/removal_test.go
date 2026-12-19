package queue

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"runtime"
	"testing"
)

func TestRemovalReportMixedFiles(t *testing.T) {
	dl := t.TempDir()
	m := newManager(t, t.TempDir(), dl, nil, nil)
	defer m.Close()
	ids := []string{"done", "paused", "changed", "missing", "legacy", "other", "history"}
	if runtime.GOOS == "windows" {
		ids = append(ids, "busy")
	}
	for _, id := range ids {
		task := &Task{ID: id, FilePath: filepath.Join(dl, id), Status: StatusCompleted, Tracking: true}
		path := task.FilePath
		if id == "paused" {
			task.Status = StatusPaused
			path = task.workingPath()
		}
		if err := os.WriteFile(path, []byte(id), 0600); err != nil {
			t.Fatal(err)
		}
		f, ok := identify(path, "", false)
		if !ok {
			t.Fatal("登记文件失败", id)
		}
		task.Outputs = []OutputFile{f}
		switch id {
		case "changed":
			if err := os.Rename(path, path+".old"); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(path, []byte("replace"), 0600); err != nil {
				t.Fatal(err)
			}
		case "missing":
			if err := os.Remove(path); err != nil {
				t.Fatal(err)
			}
		case "legacy":
			task.Tracking, task.Outputs = false, nil
		case "busy":
			h, err := os.Open(path)
			if err != nil {
				t.Fatal(err)
			}
			defer h.Close()
		}
		m.mu.Lock()
		m.tasks[id] = task
		m.order = append(m.order, id)
		m.mu.Unlock()
	}
	history, err := m.RemoveManyWithReport(context.Background(), []string{"history"}, false)
	if err != nil || history.Kept != 1 || len(history.Items) != 1 || history.Items[0].Reason != "requested" {
		t.Fatalf("仅移除历史时应告知保留成品：%+v %v", history, err)
	}
	wanted := []string{"done", "paused", "changed", "missing", "legacy", "done", "unknown"}
	failed := 0
	if runtime.GOOS == "windows" {
		wanted = append(wanted, "busy")
		failed = 1
	}
	report, err := m.RemoveManyWithReport(context.Background(), wanted, true)
	if err != nil || report.Deleted != 2 || report.Kept != 2 || report.Missing != 1 || report.Failed != failed || len(report.Items) != 5+failed {
		t.Fatalf("应按原件、变更、缺失和占用逐项统计：%+v %v", report, err)
	}
	byID := map[string]RemovalItem{}
	for _, item := range report.Items {
		byID[item.ID] = item
	}
	if byID["done"].Kind != "file" || byID["paused"].Kind != "partial" || byID["changed"].Reason != "changed" ||
		byID["legacy"].Reason != "untracked" || byID["missing"].Status != "missing" {
		t.Fatal(report)
	}
	for _, p := range []string{"done", "paused" + partialExt} {
		if _, err := os.Lstat(filepath.Join(dl, p)); !os.IsNotExist(err) {
			t.Fatalf("原件未删除：%s %v", p, err)
		}
	}
	if failed != 0 {
		sameFile(t, filepath.Join(dl, "busy"), []byte("busy"))
	}
	for _, p := range []string{"history", "other", "legacy"} {
		sameFile(t, filepath.Join(dl, p), []byte(p))
	}
	if status(m, "other") != StatusCompleted {
		t.Fatal("影响了其他任务")
	}
	sameFile(t, filepath.Join(dl, "changed"), []byte("replace"))
	sameFile(t, filepath.Join(dl, "changed.old"), []byte("changed"))
}

func TestRemovalReportRunning(t *testing.T) {
	dl := t.TempDir()
	m := newManager(t, t.TempDir(), dl, nil, nil)
	defer m.Close()
	m.Register("folder", &folderResolver{files: map[string][]byte{"own": []byte("own")}, block: make(chan struct{})})
	task, err := m.Add(AddRequest{Provider: "folder", Source: json.RawMessage("{}"), Name: "folder", NameFixed: true, Size: 3})
	if err != nil {
		t.Fatal(err)
	}
	waitFor(t, "写入临时文件", func() bool { v, _ := m.Get(task.ID); return v.Downloaded == 3 })
	dir := filepath.Join(dl, "folder"+partialExt)
	user := filepath.Join(dir, "user")
	if err := os.WriteFile(user, []byte("keep"), 0600); err != nil {
		t.Fatal(err)
	}
	report, err := m.RemoveManyWithReport(context.Background(), []string{task.ID, task.ID}, false)
	if err != nil || report.Deleted != 1 || len(report.Items) != 1 || report.Items[0].Kind != "partial" || report.Items[0].ID != task.ID {
		t.Fatalf("运行中的移除没有收到实际清理结果：%+v %v", report, err)
	}
	if _, err := os.Lstat(filepath.Join(dir, "own")); !os.IsNotExist(err) {
		t.Fatalf("临时文件未删：%v", err)
	}
	sameFile(t, user, []byte("keep"))
}
