//go:build (!cgo || nosqlite) && !noboltdb && !wasm

package torrent

import (
	"bytes"
	"os"
	"path/filepath"
	"testing"
)

// 安卓升级后，公开和私有客户端都不能把旧 SQLite 当成 Bolt 打开、改写或清理。
func TestLegacySQLiteFilesPreserved(t *testing.T) {
	m := testManager(t, nil)
	old := map[string][]byte{}
	for _, tc := range []struct {
		dir     string
		private bool
	}{{"data", false}, {"private-data", true}} {
		dir := filepath.Join(m.dir, tc.dir)
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
		for _, name := range []string{".torrent.db", ".torrent.db-wal", ".torrent.db-shm"} {
			path := filepath.Join(dir, name)
			old[path] = random(1024)
			if err := os.WriteFile(path, old[path], 0o600); err != nil {
				t.Fatal(err)
			}
		}
		if _, err := m.clientFor(tc.private); err != nil {
			t.Fatal(err)
		}
		if _, err := os.Stat(filepath.Join(dir, ".torrent.bolt.db")); err != nil {
			t.Fatal(err)
		}
	}
	m.Close()
	for path, want := range old {
		if got, err := os.ReadFile(path); err != nil || !bytes.Equal(got, want) {
			t.Fatalf("旧文件被改动 %s %v", path, err)
		}
	}
}
