package queue

import "testing"

func TestLoginWaitsBeforeFirstRequest(t *testing.T) {
	m := newManager(t, t.TempDir(), t.TempDir(), newRecorder(), nil)
	defer m.Close()
	m.mu.Lock()
	m.settings.MaxConcurrent = 0 // 只核对任务状态，测试绝不发起请求。
	m.mu.Unlock()
	add := func(status Status, login bool) string {
		t.Helper()
		v, err := m.Add(AddRequest{Provider: "direct", Name: "sample", Size: 64})
		if err != nil {
			t.Fatal(err)
		}
		m.mu.Lock()
		task := m.tasks[v.ID]
		task.Status, task.NeedLogin = status, login
		if login {
			task.Error, task.Code = "expired", "login_expired"
		}
		m.mu.Unlock()
		return v.ID
	}
	protected := add(StatusFailed, true)
	manual := add(StatusPaused, true)
	disk := add(StatusFailed, false)
	other := add(StatusFailed, true)
	normal := add(StatusFailed, true)
	removed := add(StatusFailed, true)
	if err := m.Remove(removed, false); err != nil {
		t.Fatal(err)
	}
	if err := m.AfterLogin("direct", protected, true); err != nil {
		t.Fatal(err)
	}
	if got, err := m.Get(protected); err != nil || got.Status != StatusPaused || got.NeedLogin || got.Error != "" || got.Code != "" {
		t.Error("重登后应原地等 Wi-Fi，不能先排队或继续显示登录失效")
	}
	for _, id := range []string{manual, disk, normal, protected, removed} {
		_ = m.AfterLogin("direct", id, false)
	}
	_ = m.AfterLogin("different", other, false)
	for id, want := range map[string]Status{manual: StatusPaused, disk: StatusFailed, other: StatusFailed, normal: StatusQueued, protected: StatusPaused} {
		if v, err := m.Get(id); err != nil || v.Status != want {
			t.Errorf("迟到的登录不能改变其他任务，应为 %v，实际 %v", want, v.Status)
		}
	}
	if _, err := m.Get(removed); err == nil {
		t.Fatal("已删除的任务又出现了")
	}
	if err := m.Resume(protected); err != nil {
		t.Fatal(err)
	}
	if v, _ := m.Get(protected); v.Status != StatusQueued {
		t.Fatal("允许后应能继续")
	}
}
