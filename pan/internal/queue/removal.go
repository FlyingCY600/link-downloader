package queue

import "os"

// RemovalItem 用任务 ID 和登记顺序定位文件，不在回执里附加本机路径或系统报错。
type RemovalItem struct {
	ID     string `json:"id"`
	Kind   string `json:"kind"` // file 正式文件，partial 临时文件
	Index  int    `json:"index"`
	Status string `json:"status"`           // deleted、kept、missing、failed
	Reason string `json:"reason,omitempty"` // requested、changed、untracked
}

type RemovalReport struct {
	Deleted int           `json:"deleted"`
	Kept    int           `json:"kept"`
	Missing int           `json:"missing"`
	Failed  int           `json:"failed"`
	Items   []RemovalItem `json:"items"`
}

func (r *RemovalReport) add(items []RemovalItem) {
	for _, item := range items {
		switch item.Status {
		case "deleted":
			r.Deleted++
		case "kept":
			r.Kept++
		case "missing":
			r.Missing++
		case "failed":
			r.Failed++
		}
	}
	r.Items = append(r.Items, items...)
}

// 不扫描目录，按已登记文件逐个反馈。没有归属记录时只能说明保留了原路径。
func (m *Manager) removeLocal(t *Task, completed, deleteFile bool) []RemovalItem {
	if t.FilePath == "" {
		return nil
	}
	path, kind := t.FilePath, "file"
	if !completed {
		path, kind = t.workingPath(), "partial"
	}
	var items []RemovalItem
	switch {
	case completed && !deleteFile:
		items = make([]RemovalItem, max(1, len(t.Outputs)))
		for i := range items {
			items[i] = RemovalItem{Status: "kept", Reason: "requested"}
		}
	case !t.Tracking || len(t.Outputs) == 0:
		if _, err := os.Lstat(path); os.IsNotExist(err) {
			if !completed {
				return nil // 从未生成或校验失败时已删除的临时件
			}
			items = []RemovalItem{{Status: "missing"}}
		} else {
			items = []RemovalItem{{Status: "kept", Reason: "untracked"}}
		}
	case m.pathTaken(t.ID)(path):
		items = make([]RemovalItem, len(t.Outputs))
		for i := range items {
			items[i] = RemovalItem{Status: "kept", Reason: "changed"}
		}
	default:
		items = removeOutputs(path, t.Outputs)
	}
	if t.Tracking && (!completed || deleteFile) {
		for _, p := range t.Parents {
			p.remove(t.Root, true)
		}
	}
	for i := range items {
		items[i].ID, items[i].Kind, items[i].Index = t.ID, kind, i
	}
	return items
}
