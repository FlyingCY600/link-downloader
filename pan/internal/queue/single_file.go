package queue

import (
	"errors"
	"os"

	"pandl/internal/engine"
)

func singleChanged() error {
	return engine.Permanent(errors.New("下载临时文件已变动或无法确认归属，已停止下载，请检查保存目录"))
}

// 只有同一份登记的原件可以续写。非正常退出时，最后一次记进度后文件可能
// 又写入了内容；分段只记字节数，没有对应摘要，不能仅凭 ID 认领这些字节。
// 原路径留给用户检查，重新走正常避撞流程。不同 ID 仍由 preparePath 拦下。
// verifiable 表示平台给了整文件校验值：下完会整份核对，对不上就删掉重下，
// 这时同一个文件可以从存下的进度接着用。
func (m *Manager) checkSingleResume(t *Task, verifiable bool) {
	if t.FilePath == "" {
		return
	}
	if t.Tracking && len(t.Outputs) > 0 {
		if len(t.Outputs) != 1 || t.Outputs[0].Relative != "" {
			return
		}
		// 老版本校验失败后已删坏件并清零，但旧登记可能仍在。只允许独占重建，
		// 如果同名文件已存在则照常核对原件，不能把替换件当新下载打开。
		if !t.State.Started && t.Downloaded == 0 {
			if _, err := os.Lstat(t.workingPath()); os.IsNotExist(err) {
				m.mu.Lock()
				t.Outputs = nil
				m.mu.Unlock()
				return
			}
		}
		if !t.Recheck {
			return
		}
		before := t.Outputs[0]
		now, ok := identify(t.workingPath(), "", false)
		if !ok || now.ID != before.ID || now == before {
			return
		}
		// 进度是刷盘之后才保存的（engine.Download.Checkpoint），存下的字节一定已在磁盘上；
		// 之后多写的部分续传时从断点重新下载覆盖。文件变短不是下载器自己写成的，照旧另起新文件。
		if verifiable && now.Size >= before.Size {
			m.mu.Lock()
			t.Outputs[0] = now
			m.mu.Unlock()
			return
		}
	} else if _, err := os.Lstat(t.workingPath()); os.IsNotExist(err) {
		return
	}
	m.mu.Lock()
	t.FilePath = ""
	t.Parents, t.Outputs = nil, nil
	t.State = engine.State{Size: -1}
	t.Downloaded = 0
	t.Notice = "无法核实原来的下载进度，已保留旧临时文件，改用新文件重新下载。"
	m.mu.Unlock()
}

// 在公布下载进度前独占创建并登记原件。不使用先判断不存在、随后截断打开的流程。
func (m *Manager) prepareSingle(t *Task) error {
	if len(t.Outputs) == 0 {
		path := t.workingPath()
		h, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_RDWR, 0644)
		if err != nil {
			if os.IsExist(err) {
				return singleChanged()
			}
			return engine.WriteError(err)
		}
		st, err := h.Stat()
		var id string
		if err == nil {
			id = fileID(h, st)
		}
		h.Close()
		f, ok := identify(path, "", false)
		if !ok || id != f.ID || f.Size != 0 {
			return singleChanged()
		}
		m.mu.Lock()
		t.Tracking = true
		t.Outputs = []OutputFile{f}
		t.State = engine.State{Size: -1}
		t.Downloaded = 0
		m.mu.Unlock()
	} else if !t.Tracking || len(t.Outputs) != 1 || t.Outputs[0].Relative != "" {
		return singleChanged()
	}
	m.mu.Lock()
	t.Recheck = false
	m.mu.Unlock()
	return nil
}

func (f OutputFile) acceptSingle(h *os.File) error {
	st, err := h.Stat()
	if err != nil || f.ID == "" || !st.Mode().IsRegular() || fileID(h, st) != f.ID ||
		st.Size() != f.Size || st.ModTime().UnixNano() != f.Modified {
		return singleChanged()
	}
	if info, err := os.Lstat(h.Name()); err != nil || !info.Mode().IsRegular() || !os.SameFile(info, st) {
		return singleChanged()
	}
	return nil
}

func checkSingle(path string, outputs []OutputFile) error {
	f, ok := identify(path, "", false)
	if !ok || len(outputs) != 1 || outputs[0] != f {
		return singleChanged()
	}
	return nil
}

// 校验失败不代表原路径下此刻还是下载器写出的文件。删除成功后才清掉旧记录，
// 否则原任务重试既会误报文件被换掉，也可能把别人的文件当成坏件清掉。
func (m *Manager) discardCorrupt(t *Task, path string) error {
	m.filesMu.Lock()
	defer m.filesMu.Unlock()
	if err := checkSingle(path, t.Outputs); err != nil {
		return err
	}
	if err := os.Remove(path); err != nil {
		return engine.Permanent(errors.New("文件校验失败，无法删除损坏的临时文件，请检查文件是否被占用"))
	}
	m.mu.Lock()
	t.State = engine.State{Size: -1}
	t.Downloaded = 0
	t.Outputs = nil
	m.saveLocked()
	m.mu.Unlock()
	return engine.ErrCorrupted
}
