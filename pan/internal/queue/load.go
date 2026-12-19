package queue

import (
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"strings"

	"pandl/internal/share"
)

// 每个文件读一次。能认出的记录照常用，坏的部分随整个原件另存；备份失败时不能让空表覆盖原件。
func readSaved(path string, load func(map[string]json.RawMessage) bool) error {
	raw, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	var obj map[string]json.RawMessage
	if json.Unmarshal(raw, &obj) == nil && obj != nil && load(obj) {
		return nil
	}
	f, err := os.CreateTemp(filepath.Dir(path), filepath.Base(path)+".broken-*")
	if err != nil {
		return fmt.Errorf("无法备份损坏的文件：%w", err)
	}
	_, err = f.Write(raw)
	if err == nil {
		err = f.Sync()
	}
	closeErr := f.Close()
	if err != nil {
		return err
	}
	if closeErr != nil {
		return closeErr
	}
	log.Printf("部分内容无法读取，原件已备份：%s", f.Name())
	return nil
}

func (m *Manager) loadTasks(obj map[string]json.RawMessage) bool {
	ok, recognized := true, len(obj) == 0
	for _, key := range []string{"tasks", "cleanups"} {
		// 旧版解到结构体时不区分大小写。冲突时只用标准键，保留原件供恢复。
		var matches []string
		for name := range obj {
			if strings.EqualFold(name, key) {
				matches = append(matches, name)
			}
		}
		if len(matches) == 0 {
			continue
		}
		recognized = true
		data := obj[matches[0]]
		if len(matches) > 1 {
			ok = false
			data = obj[key]
		}
		var rows []json.RawMessage
		if json.Unmarshal(data, &rows) != nil {
			ok = false
			continue
		}
		for _, row := range rows {
			if key == "cleanups" {
				var c Cleanup
				if json.Unmarshal(row, &c) != nil || c.Provider == "" || len(c.Source) == 0 || string(c.Source) == "null" {
					ok = false
					continue
				}
				m.cleanups = append(m.cleanups, c)
				continue
			}
			t := new(Task)
			if json.Unmarshal(row, t) != nil || t.ID == "" || m.tasks[t.ID] != nil {
				ok = false
				continue
			}
			switch t.Status {
			case StatusRunning:
				t.Recheck = t.FilePath != "" && t.Provider != share.Torrent
				t.Crashes++
				t.Status = StatusQueued
				if t.Crashes >= 2 {
					t.Status = StatusPaused
					t.Code = "crash"
					t.Error = "下载时组件连续退出，已暂停，请手动继续"
				}
			case StatusFailed:
				if t.RetryAt != 0 {
					t.Status = StatusQueued
					t.RetryAt = 0
				}
			case StatusQueued:
				t.RetryAt = 0 // 旧进程的网络等待定时器已退出，重开后重新调度。
			case StatusPaused, StatusCompleted:
			default:
				ok = false
				continue
			}
			m.tasks[t.ID] = t
			m.order = append(m.order, t.ID)
		}
	}
	return ok && recognized
}
