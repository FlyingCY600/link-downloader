package main

import (
	"bytes"
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"testing"

	"pandl/internal/config"
	"pandl/internal/core"
	"pandl/internal/queue"
)

func TestRemoveManyReportsPreservedFile(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "private.bin")
	if err := os.WriteFile(path, []byte("keep"), 0600); err != nil {
		t.Fatal(err)
	}
	b, err := json.Marshal(map[string]any{"tasks": []queue.Task{{ID: "a", FilePath: path, Status: queue.StatusCompleted}}})
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "tasks.json"), b, 0600); err != nil {
		t.Fatal(err)
	}
	q, err := queue.New(queue.Options{DataDir: dir, Defaults: config.Defaults(dir)})
	if err != nil {
		t.Fatal(err)
	}
	q.Start()
	defer q.Close()
	s := &server{core: &core.Core{Queue: q}}
	got, err := methods["removeMany"].run(s, context.Background(), params{IDs: []string{"a"}, DeleteFile: true})
	if err != nil {
		t.Fatal(err)
	}
	if b, err := os.ReadFile(path); err != nil || string(b) != "keep" {
		t.Fatalf("未登记文件必须原样保留：%v", err)
	}
	raw, err := json.Marshal(got)
	if err != nil {
		t.Fatal(err)
	}
	var result struct {
		Kept  int
		Items []struct{ ID, Kind, Status, Reason string }
	}
	if err := json.Unmarshal(raw, &result); err != nil || result.Kept != 1 || len(result.Items) != 1 || bytes.Contains(raw, []byte("private.bin")) {
		t.Fatalf("移除结果缺失或包含本机文件名：%s", raw)
	}
	item := result.Items[0]
	if item.ID != "a" || item.Kind != "file" || item.Status != "kept" || item.Reason != "untracked" {
		t.Fatalf("移除结果不明确：%s", raw)
	}
}
