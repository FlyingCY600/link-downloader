package torrent

import (
	"fmt"
	"os"
	"path/filepath"
	"strconv"

	"github.com/anacrolix/torrent/metainfo"
	"pandl/internal/engine"
	"pandl/internal/fsutil"
)

// 只把勾选项交给正式目录。跨文件分块带来的其余字节单独存放，
// 否则用户在暂停期间放进来的同名文件，既可能被写入，也可能被当作残留删掉。
type workFiles struct {
	root     string
	names    []string
	spill    string
	spillDir os.FileInfo
	owned    map[string]os.FileInfo
	guard    *engine.OutputGuard
	rel      func(int) string
	single   bool
	original os.FileInfo
}

func planWork(base string, info *metainfo.Info, sel []int, rel func(int) string) (*workFiles, error) {
	files := info.UpvertedFiles()
	w := &workFiles{root: base, names: make([]string, len(files)), rel: rel, single: single(info)}
	edges := make(map[int]bool)
	for _, i := range sel {
		w.names[i] = rel(i)
		if files[i].Length > 0 {
			edges[files[i].BeginPieceIndex(info.PieceLength)] = true
			edges[files[i].EndPieceIndex(info.PieceLength)-1] = true
		}
	}
	if w.single {
		w.names[0] += ".part"
		if h, err := os.Open(filepath.Join(base, w.names[0])); err == nil {
			w.original, err = h.Stat()
			h.Close()
			if err != nil {
				return nil, engine.WriteError(err)
			}
		} else if !os.IsNotExist(err) {
			return nil, engine.WriteError(err)
		}
		return w, nil
	}
	if len(sel) == len(files) {
		return w, nil
	}
	// 临时分块不放在将来要整体交付的目录内，异常退出也不会混进成品。
	w.root = filepath.Dir(base)
	for _, i := range sel {
		w.names[i] = filepath.Join(filepath.Base(base), w.names[i])
	}
	dir, err := os.MkdirTemp(w.root, ".bt-")
	if err != nil {
		return nil, engine.WriteError(err)
	}
	w.spill = dir
	w.spillDir, err = os.Lstat(dir)
	if err != nil {
		return nil, engine.WriteError(err)
	}
	w.owned = make(map[string]os.FileInfo)
	for i, f := range files {
		if w.names[i] != "" {
			continue
		}
		name := strconv.Itoa(i)
		w.names[i] = filepath.Join(filepath.Base(dir), name)
		// 没有共同分块的文件不会被写入。库还会为零长度条目创建文件。
		if f.Length != 0 && !edges[f.BeginPieceIndex(info.PieceLength)] && !edges[f.EndPieceIndex(info.PieceLength)-1] {
			continue
		}
		p := filepath.Join(dir, name)
		h, e := os.OpenFile(p, os.O_CREATE|os.O_EXCL|os.O_RDWR, 0600)
		if e != nil {
			w.cleanup()
			return nil, engine.WriteError(e)
		}
		st, e := h.Stat()
		if e == nil {
			w.owned[p] = st
			e = prepareSpill(h)
		}
		h.Close()
		if e != nil {
			w.cleanup()
			return nil, engine.WriteError(e)
		}
	}
	return w, nil
}

func (w *workFiles) accept(i int, h *os.File) bool {
	if before, ok := w.owned[filepath.Join(w.root, w.names[i])]; ok {
		now, err := h.Stat()
		return err == nil && os.SameFile(before, now)
	}
	if w.single {
		if w.original != nil {
			now, err := h.Stat()
			if err != nil || !os.SameFile(w.original, now) {
				return false
			}
		}
		return w.guard == nil || w.guard.Accept("", h)
	}
	return w.guard == nil || w.guard.Accept(w.rel(i), h)
}

func (w *workFiles) ownsSpillDir() bool {
	st, err := os.Lstat(w.spill)
	return err == nil && st.IsDir() && st.Mode()&os.ModeSymlink == 0 && os.SameFile(w.spillDir, st)
}

func (w *workFiles) cleanup() {
	if w.spill == "" || !w.ownsSpillDir() {
		return
	}
	for p, st := range w.owned {
		if now, err := os.Lstat(p); err == nil && now.Mode().IsRegular() && os.SameFile(st, now) {
			_ = os.Remove(p)
		}
	}
	if w.ownsSpillDir() {
		_ = os.Remove(w.spill)
	}
}

// 收到字节和校验通过都不能代替核对最终落盘结果。
func (w *workFiles) finish(info *metainfo.Info, sel []int, path string) error {
	files := info.UpvertedFiles()
	for _, i := range sel {
		p := filepath.Join(w.root, w.names[i])
		st, err := os.Lstat(p)
		if err != nil || !st.Mode().IsRegular() || st.Size() != files[i].Length {
			return engine.Permanent(fmt.Errorf("种子文件缺失或大小不符：%s", filepath.Base(p)))
		}
		if w.guard != nil && !w.guard.Unchanged(w.relative(i), st.Size(), st.ModTime().UnixNano()) {
			return engine.Permanent(fmt.Errorf("种子文件在校验后发生变动，已停止整理：%s", filepath.Base(p)))
		}
	}
	if w.single {
		h, err := os.Open(path + ".part")
		if err != nil {
			return engine.WriteError(err)
		}
		ok := w.accept(0, h)
		h.Close()
		if !ok {
			return engine.Permanent(fmt.Errorf("种子临时文件已变动，已停止整理"))
		}
		if err := fsutil.RenameNew(path+".part", path); err != nil {
			return engine.Permanent(fmt.Errorf("整理下载好的文件失败：%w", err))
		}
	}
	return nil
}
