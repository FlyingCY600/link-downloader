package torrent

import (
	"bytes"
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/anacrolix/torrent"
	"github.com/anacrolix/torrent/metainfo"
	"github.com/anacrolix/torrent/storage"

	"pandl/internal/engine"
)

func testWholeSource(t *testing.T, m *Manager, mi *metainfo.MetaInfo) *engine.Source {
	t.Helper()
	s := open(t, m, mi)
	root, err := s.List(context.Background(), "")
	if err != nil {
		t.Fatal(err)
	}
	_, _, raw, err := s.Bundle(root)
	if err != nil {
		t.Fatal(err)
	}
	src, err := NewResolver(m).Resolve(context.Background(), raw, false)
	if err != nil {
		t.Fatal(err)
	}
	return src
}

// 第一次取进度后才接通本机来源。暂停定时轮询，整份种子校验完应能独立唤醒，
// 仍要通过最后一次进度汇报、取消检查和文件交付。
func TestVerifiedTorrentWakesFetch(t *testing.T) {
	data := random(128 << 10)
	mi, seeder := seed(t, t.TempDir(), "ready.bin", map[string][]byte{"": data}, 0)
	for _, tc := range []struct {
		name        string
		cancelAtEnd bool
	}{{"finish", false}, {"cancel", true}} {
		t.Run(tc.name, func(t *testing.T) {
			m := testManager(t, seeder)
			m.testPoll = make(chan time.Time)
			var active *torrent.Torrent
			m.testAdded = func(tt *torrent.Torrent) { active = tt }
			src := testWholeSource(t, m, mi)
			dest := filepath.Join(t.TempDir(), "ready.bin.pandl")
			ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
			defer cancel()
			var last engine.FetchProgress
			verified := false
			err := src.Fetch(ctx, dest, func(p engine.FetchProgress) {
				last = p
				if !verified {
					if p.Done != 0 {
						t.Fatalf("连接前进度错误：%+v", p)
					}
					active.AddClientPeer(seeder)
					select {
					case <-active.Complete().On():
						verified = true
					case <-ctx.Done():
						t.Fatal("本机来源未完成分块校验")
					}
				} else if tc.cancelAtEnd && p.Done == int64(len(data)) {
					cancel()
				}
			})
			if !verified || last.Done != int64(len(data)) || last.Received != int64(len(data)) {
				t.Fatalf("校验完成 %v，未等到最终进度：%+v，返回 %v", verified, last, err)
			}
			if tc.cancelAtEnd {
				if !errors.Is(err, context.Canceled) {
					t.Fatalf("最后一次进度汇报时取消，实际 %v", err)
				}
				if _, err := os.Stat(dest); !os.IsNotExist(err) {
					t.Fatal("取消后不应交付成品")
				}
				dest += ".part"
			} else if err != nil {
				t.Fatal(err)
			}
			if got, err := os.ReadFile(dest); err != nil || !bytes.Equal(got, data) {
				t.Fatalf("内容不符：%v", err)
			}
		})
	}
}

// 已经收到整份数据，但校验还排在队里。末字节错误，即使进度刚好轮询到
// 这个时刻，也不能报告完成或把 .part 当成成品。重开后再用正常节点补坏片。
func TestBadTailWaitingForHash(t *testing.T) {
	const piece = 64 << 10
	data := random(2 * piece)
	dir := t.TempDir()
	mi, seeder := seed(t, dir, "tail.bin", map[string][]byte{"": data}, 0)
	bad := bytes.Clone(data)
	bad[len(bad)-1] ^= 1
	if err := os.WriteFile(filepath.Join(dir, "tail.bin"), bad, 0600); err != nil {
		t.Fatal(err)
	}
	m := testManager(t, seeder)
	config := m.testConfig
	m.testConfig = func(c *torrent.ClientConfig) {
		config(c)
		c.PieceHashersPerTorrent = 0 // 延迟校验，固定住写完到确认之间的窗口
	}
	dest := filepath.Join(t.TempDir(), "tail.bin.pandl")
	other := dest + ".other.part"
	if err := os.WriteFile(other, []byte("keep"), 0600); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	checking := false
	ctx = engine.WithPhaseReporter(ctx, func(s string) {
		if strings.Contains(s, "核对") || strings.Contains(s, "校验") {
			checking = true
		}
	})
	var received, reported int64
	err := testWholeSource(t, m, mi).Fetch(ctx, dest, func(p engine.FetchProgress) {
		reported = max(reported, p.Done)
		if received >= int64(len(data)) {
			cancel()
		}
		received = p.Received
	})
	if received < int64(len(data)) {
		t.Fatalf("没有进入校验等待，已接收 %d，返回 %v", received, err)
	}
	if reported != 0 || !errors.Is(err, context.Canceled) || !checking {
		t.Errorf("校验排队时错误，已报完成 %d 字节，提示校验 %v，取消结果 %v", reported, checking, err)
	}
	if _, err := os.Stat(dest); !os.IsNotExist(err) {
		t.Fatal("校验前就交付了成品")
	}
	if got, err := os.ReadFile(dest + ".part"); err != nil || !bytes.Equal(got, bad) {
		t.Fatalf("没有复现含坏尾片的临时文件，%v", err)
	}
	m.Close()
	_, good := seed(t, t.TempDir(), "tail.bin", map[string][]byte{"": data}, 0)
	retry, stop := context.WithTimeout(context.Background(), 10*time.Second)
	defer stop()
	err = testWholeSource(t, testManager(t, good), mi).Fetch(retry, dest, func(p engine.FetchProgress) { received = p.Received })
	if err != nil {
		t.Fatal(err)
	}
	if got, err := os.ReadFile(dest); err != nil || !bytes.Equal(got, data) || received != piece {
		t.Fatalf("应只补坏尾片，还原原始数据，收到 %d 字节，%v", received, err)
	}
	if got, err := os.ReadFile(other); err != nil || string(got) != "keep" {
		t.Fatal("旁边的文件变动")
	}
}

// 回环节点确实提供了前两块，但缺最后一块。不能把这种等待当成校验或成功。
func TestConnectedPeerMissingTail(t *testing.T) {
	const piece = 64 << 10
	data := random(3 * piece)
	mi, good := seed(t, t.TempDir(), "partial.bin", map[string][]byte{"": data}, 0)
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "partial.bin.part"), data[:2*piece], 0600); err != nil {
		t.Fatal(err)
	}
	peer := testManager(t, nil)
	config := peer.testConfig
	peer.testConfig = func(c *torrent.ClientConfig) {
		config(c)
		c.Seed = true
		c.DefaultStorage = storage.NewFileOpts(storage.NewFileClientOpts{ClientBaseDir: dir, DisableMmap: true})
	}
	client, err := peer.getClient()
	if err != nil {
		t.Fatal(err)
	}
	partial, err := client.AddTorrent(mi)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 18*time.Second)
	defer cancel()
	if err := partial.VerifyDataContext(ctx); err != nil || partial.Stats().PiecesComplete != 2 {
		t.Fatalf("无法建立缺尾片的节点，%v", err)
	}
	src := testWholeSource(t, testManager(t, client), mi)
	dest := filepath.Join(t.TempDir(), "partial.bin.pandl")
	var progress engine.FetchProgress
	var reason string
	ctx = engine.WithPhaseReporter(ctx, func(s string) {
		reason = s
		if strings.Contains(s, "没有剩下的部分") {
			cancel()
		}
	})
	err = src.Fetch(ctx, dest, func(p engine.FetchProgress) { progress = p })
	if !errors.Is(err, context.Canceled) || progress.Peers < 1 || progress.Done != 2*piece {
		t.Fatalf("未按预期进入缺片等待并取消，进度 %+v，提示 %q，返回 %v", progress, reason, err)
	}
	if _, err := os.Stat(dest); !os.IsNotExist(err) {
		t.Fatal("尾片没到就交付了成品")
	}
	retry, stop := context.WithTimeout(context.Background(), 10*time.Second)
	defer stop()
	err = testWholeSource(t, testManager(t, good), mi).Fetch(retry, dest, func(p engine.FetchProgress) { progress = p })
	if err != nil {
		t.Fatal(err)
	}
	if got, err := os.ReadFile(dest); err != nil || !bytes.Equal(got, data) || progress.Received != piece {
		t.Fatalf("应只补缺的尾片且成品逐字节一致，收到 %d 字节，%v", progress.Received, err)
	}
}
