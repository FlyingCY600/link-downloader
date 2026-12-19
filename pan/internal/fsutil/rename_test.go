package fsutil

import (
	"os"
	"path/filepath"
	"testing"
)

func TestRenameNewKeepsBoth(t *testing.T) {
	dir := t.TempDir()
	a, b := filepath.Join(dir, "tmp"), filepath.Join(dir, "final")
	for _, name := range []string{a, b} {
		if err := os.WriteFile(name, []byte(name), 0600); err != nil {
			t.Fatal(err)
		}
	}
	if err := RenameNew(a, b); err == nil {
		t.Fatal("不应覆盖")
	}
	for _, name := range []string{a, b} {
		if got, err := os.ReadFile(name); err != nil || string(got) != name {
			t.Fatal("源文件或目标文件被修改")
		}
	}
	if err := RenameNew(a, b+"2"); err != nil {
		t.Fatal(err)
	}
}
