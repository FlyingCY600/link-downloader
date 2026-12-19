package fsutil

import (
	"errors"
	"os"
	"path/filepath"
	"testing"

	"golang.org/x/sys/unix"
)

// 安卓共享存储对防覆盖标志一律返回 EINVAL。收尾改名要退回先查后改，已有文件仍不能被覆盖。
func TestRenameNewWithoutNoReplaceSupport(t *testing.T) {
	for _, code := range []error{unix.EINVAL, unix.ENOSYS, unix.ENOTSUP} {
		calls := 0
		old := renameNoReplace
		renameNoReplace = func(src, dst string) error { calls++; return code }
		dir := t.TempDir()
		a, b := filepath.Join(dir, "tmp"), filepath.Join(dir, "final")
		for _, name := range []string{a, b} {
			if err := os.WriteFile(name, []byte(name), 0600); err != nil {
				t.Fatal(err)
			}
		}
		err := RenameNew(a, b)
		if !errors.Is(err, os.ErrExist) {
			t.Fatalf("%v 目标已存在时应拒绝，得到 %v", code, err)
		}
		for _, name := range []string{a, b} {
			if got, err := os.ReadFile(name); err != nil || string(got) != name {
				t.Fatalf("%v 源文件或目标文件被修改", code)
			}
		}
		if err := RenameNew(a, b+"2"); err != nil {
			t.Fatalf("%v 目标不存在时应改名成功，得到 %v", code, err)
		}
		if got, err := os.ReadFile(b + "2"); err != nil || string(got) != a {
			t.Fatalf("%v 改名后的内容不对", code)
		}
		if _, err := os.Lstat(a); !os.IsNotExist(err) {
			t.Fatalf("%v 原文件还在", code)
		}
		// 文件夹（多文件种子的临时目录）同样要能改名。
		if err := os.Mkdir(filepath.Join(dir, "d.pandl"), 0700); err != nil {
			t.Fatal(err)
		}
		if err := RenameNew(filepath.Join(dir, "d.pandl"), filepath.Join(dir, "d")); err != nil {
			t.Fatalf("%v 文件夹改名失败 %v", code, err)
		}
		renameNoReplace = old
		if calls != 3 {
			t.Fatalf("%v 应先试原子改名，实际调用 %d 次", code, calls)
		}
	}
	// 其他错误不退回普通改名。
	old := renameNoReplace
	defer func() { renameNoReplace = old }()
	renameNoReplace = func(src, dst string) error { return unix.EACCES }
	dir := t.TempDir()
	a := filepath.Join(dir, "tmp")
	if err := os.WriteFile(a, []byte("x"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := RenameNew(a, filepath.Join(dir, "final")); !errors.Is(err, unix.EACCES) {
		t.Fatalf("权限错误应原样返回，得到 %v", err)
	}
	if _, err := os.Lstat(a); err != nil {
		t.Fatal("权限错误后原文件应保留")
	}
}
