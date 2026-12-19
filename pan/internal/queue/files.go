package queue

import (
	"errors"
	"os"
	"path/filepath"
)

// OutputFile 的相对路径为空表示单文件任务。只记录下载器报告的路径，不扫描目录。
type OutputFile struct {
	Relative string `json:"relative"`
	ID       string `json:"id"`
	Size     int64  `json:"size"`
	Modified int64  `json:"modified"`
}

func identify(base, rel string, dir bool) (OutputFile, bool) {
	f, err := inspectOutput(base, rel, dir)
	return f, err == nil
}

var errOutputChanged = errors.New("文件已变动或无法确认归属")

func inspectOutput(base, rel string, dir bool) (OutputFile, error) {
	if rel != "" && !filepath.IsLocal(rel) {
		return OutputFile{}, errOutputChanged
	}
	path := filepath.Join(base, rel)
	for parent := path; parent != filepath.Clean(base); {
		parent = filepath.Dir(parent)
		info, err := os.Lstat(parent)
		if err != nil {
			return OutputFile{}, err
		}
		if !info.IsDir() || info.Mode()&os.ModeSymlink != 0 {
			return OutputFile{}, errOutputChanged
		}
	}
	info, err := os.Lstat(path)
	if err != nil {
		return OutputFile{}, err
	}
	if info.IsDir() != dir || (!dir && !info.Mode().IsRegular()) || info.Mode()&os.ModeSymlink != 0 {
		return OutputFile{}, errOutputChanged
	}
	f, err := os.Open(path)
	if err != nil {
		return OutputFile{}, err
	}
	defer f.Close()
	st, err := f.Stat()
	if err != nil {
		return OutputFile{}, err
	}
	if !os.SameFile(info, st) {
		return OutputFile{}, errOutputChanged
	}
	id := fileID(f, st)
	if id == "" {
		return OutputFile{}, errOutputChanged
	}
	return OutputFile{Relative: rel, ID: id, Size: st.Size(), Modified: st.ModTime().UnixNano()}, nil
}

func (p OutputFile) remove(base string, dir bool) bool {
	return p.removeChecked(base, dir) == nil
}

func (p OutputFile) removeChecked(base string, dir bool) error {
	now, err := inspectOutput(base, p.Relative, dir)
	if err != nil {
		return err
	}
	if now.ID != p.ID || (!dir && now != p) {
		return errOutputChanged
	}
	return os.Remove(filepath.Join(base, p.Relative))
}

func recordOutputs(path string, selected []string, interrupted bool) []OutputFile {
	if len(selected) == 0 {
		selected = []string{""}
	}
	var result []OutputFile
	for _, name := range selected {
		if f, ok := identify(path, name, false); ok {
			result = append(result, f)
		}
		if interrupted && name != "" {
			if f, ok := identify(path, name+".part", false); ok {
				result = append(result, f)
			}
		}
	}
	return result
}

func removeOutputs(path string, files []OutputFile) []RemovalItem {
	items := make([]RemovalItem, len(files))
	for i, f := range files {
		err := f.removeChecked(path, false)
		switch {
		case err == nil:
			items[i].Status = "deleted"
		case errors.Is(err, errOutputChanged):
			items[i].Status, items[i].Reason = "kept", "changed"
		case errors.Is(err, os.ErrNotExist):
			items[i].Status = "missing"
		default:
			items[i].Status = "failed"
		}
		if err != nil || f.Relative == "" {
			continue
		}
		for parent := filepath.Dir(f.Relative); parent != "."; parent = filepath.Dir(parent) {
			if os.Remove(filepath.Join(path, parent)) != nil {
				break
			}
		}
		_ = os.Remove(path) // 只会删掉空目录
	}
	return items
}

// 多个分享任务可能共用几级目录。只登记本次要创建的目录或同批任务已经创建的目录。
func (m *Manager) newParents(t *Task) []string {
	if t.Root == "" {
		return nil
	}
	rel, err := filepath.Rel(t.Root, t.SaveDir)
	if err != nil || !filepath.IsLocal(rel) {
		return nil
	}
	var names []string
	for ; rel != "."; rel = filepath.Dir(rel) {
		dir := filepath.Join(t.Root, rel)
		if _, err := os.Lstat(dir); os.IsNotExist(err) {
			names = append(names, rel)
			continue
		}
		now, ok := identify(t.Root, rel, true)
		if !ok {
			break
		}
		found := false
		m.mu.Lock()
		for _, other := range m.tasks {
			if other.Root == t.Root {
				for _, p := range other.Parents {
					if p.ID == now.ID && p.Relative == rel {
						found = true
						break
					}
				}
			}
			if found {
				break
			}
		}
		m.mu.Unlock()
		if found {
			names = append(names, rel)
		}
	}
	return names
}

func recordParents(root string, names []string) []OutputFile {
	var result []OutputFile
	for _, rel := range names {
		if p, ok := identify(root, rel, true); ok {
			result = append(result, p)
		}
	}
	return result
}
