package queue

// AfterLogin 只处理因本次所登录的网盘失效而失败的任务。
func (m *Manager) AfterLogin(provider, id string, wait bool) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	t := m.tasks[id]
	if t == nil || m.closed || t.Provider != provider || t.Status != StatusFailed || !t.NeedLogin {
		return nil // 迟到的回信不能恢复已暂停的任务，也不能重试另一种失败。
	}
	if !wait {
		if m.resumeLocked(t) {
			m.scheduleLocked()
		}
		return nil
	}
	// 普通 Pause 不处理永久失败。此处直接进入暂停，不能先排队再补发暂停。
	m.stopTimerLocked(id)
	t.Status, t.RetryAt = StatusPaused, 0
	t.Error, t.NeedLogin, t.Code = "", false, ""
	m.saveLocked()
	m.events.TaskUpdated(m.viewLocked(t))
	return nil
}
