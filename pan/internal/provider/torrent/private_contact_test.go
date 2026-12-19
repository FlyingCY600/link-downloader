package torrent

import (
	"context"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"sync/atomic"
	"testing"
	"time"

	"github.com/anacrolix/dht/v2"
	"github.com/anacrolix/dht/v2/krpc"
	"github.com/anacrolix/torrent"
	"github.com/anacrolix/torrent/bencode"
)

// 假 DHT 只计数，不开端口、不发包。两个 Tracker 和做种端也只绑定回环。
type countingDHT struct{ calls atomic.Int32 }

func (*countingDHT) Stats() any                  { return nil }
func (*countingDHT) ID() [20]byte                { return [20]byte{} }
func (*countingDHT) Addr() net.Addr              { return &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 1} }
func (*countingDHT) AddNode(krpc.NodeInfo) error { return nil }
func (*countingDHT) Ping(*net.UDPAddr)           {}
func (*countingDHT) WriteStatus(io.Writer)       {}
func (s *countingDHT) Announce([20]byte, int, bool) (torrent.DhtAnnounce, error) {
	s.calls.Add(1)
	return emptyAnnounce{}, nil
}

type emptyAnnounce struct{}

func (emptyAnnounce) Close() {}
func (emptyAnnounce) Peers() <-chan dht.PeersValues {
	ch := make(chan dht.PeersValues)
	close(ch)
	return ch
}

func TestPrivateContact(t *testing.T) {
	for _, test := range []struct {
		name  string
		keyed bool
	}{
		{"普通磁链对照", false},
		{"带密钥磁链中夹有公开地址", true},
	} {
		t.Run(test.name, func(t *testing.T) {
			var own, public atomic.Int32
			serve := func(hits *atomic.Int32) string {
				s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
					hits.Add(1)
					_, _ = io.WriteString(w, "d8:intervali1800e5:peers0:e")
				}))
				t.Cleanup(s.Close)
				return s.URL
			}
			ownURL, publicURL := serve(&own), serve(&public)+"/announce"
			if test.keyed {
				ownURL += "/0123456789abcdef0123"
			}
			ownURL += "/announce"
			parent := t.TempDir()
			mi, _ := seed(t, parent, "tiny.bin", map[string][]byte{"": []byte("synthetic")}, 0)
			info, _ := mi.UnmarshalInfo()
			info.Private = &test.keyed
			mi.InfoBytes, _ = bencode.Marshal(info)
			seeder := seedInfo(t, parent, mi, 0)
			m := testManager(t, seeder)
			config := m.testConfig
			var restricted bool
			m.testConfig = func(cfg *torrent.ClientConfig) {
				if cfg.NoDHT && !cfg.PeriodicallyAnnounceTorrentsToDht && cfg.DisablePEX && cfg.LocalServiceDiscovery == nil {
					restricted = true
				}
				config(cfg)
				cfg.DisableTrackers = false
				cfg.HTTPProxy = nil
				cfg.NoUpload = true
			}
			cl, err := m.getClient()
			if err != nil {
				t.Fatal(err)
			}
			d := new(countingDHT)
			cl.AddDhtServer(d)
			// 拿到种子信息前先等 Tracker 回应，不让本地做种端提前完成解析。
			m.testAdded = func(tt *torrent.Torrent) {
				for i := 0; i < 100 && own.Load() == 0; i++ {
					time.Sleep(10 * time.Millisecond)
				}
				time.Sleep(150 * time.Millisecond)
				tt.AddClientPeer(seeder)
			}
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			uri := "magnet:?xt=urn:btih:" + mi.HashInfoBytes().HexString() +
				"&tr=" + url.QueryEscape(ownURL) + "&tr=" + url.QueryEscape(publicURL)
			if test.keyed {
				uri += "&xs=" + url.QueryEscape(publicURL) + "&ws=" + url.QueryEscape(publicURL)
			}
			got, err := m.magnetInfo(ctx, uri)
			if err != nil {
				t.Fatal(err)
			}
			if own.Load() == 0 || (d.calls.Load() > 0) == test.keyed || (public.Load() > 0) == test.keyed {
				t.Errorf("自身 Tracker %d 次，普通 Tracker %d 次，DHT %d 次", own.Load(), public.Load(), d.calls.Load())
			}
			if test.keyed {
				if !restricted || len(got.UrlList) > 0 {
					t.Error("应先禁用公开节点发现且不保留额外来源")
				}
				list := got.UpvertedAnnounceList().DistinctValues()
				if len(list) != 1 || list[0] != ownURL {
					t.Errorf("私有种子缓存混入普通 Tracker，共 %d 个", len(list))
				}
				// 同一哈希之前从无密钥的地址打开过，重开应以本次明确给定的密钥为准。
				got.AnnounceList = [][]string{{publicURL}}
				got.Announce = publicURL
				if err := m.saveCached(got, mi.HashInfoBytes()); err != nil {
					t.Fatal(err)
				}
				if _, err := m.magnetInfo(ctx, uri); err != nil {
					t.Fatal(err)
				}
				saved, err := m.loadCached(mi.HashInfoBytes())
				if err != nil {
					t.Fatal(err)
				}
				list = saved.UpvertedAnnounceList().DistinctValues()
				if len(list) != 1 || list[0] != ownURL || saved.Announce == publicURL {
					t.Error("重开带密钥的链接后旧缓存仍有普通地址")
				}
				// 缓存后来被换成了另一份私有种子。不能用本次地址改写它。
				info.Name = "different.bin"
				saved.InfoBytes, _ = bencode.Marshal(info)
				saved.AnnounceList = [][]string{{publicURL}}
				if err := m.saveCached(saved, mi.HashInfoBytes()); err != nil {
					t.Fatal(err)
				}
				if _, err := m.magnetInfo(ctx, uri); err == nil {
					t.Error("不同种子的缓存不能接受本次密钥")
				}
				check, err := m.loadCached(mi.HashInfoBytes())
				if err != nil || len(check.AnnounceList) != 1 || len(check.AnnounceList[0]) != 1 || check.AnnounceList[0][0] != publicURL {
					t.Error("修改了被换过的缓存")
				}
			}
		})
	}
}
