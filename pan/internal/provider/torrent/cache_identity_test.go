package torrent

import (
	"bytes"
	"context"
	"crypto/sha1"
	"encoding/json"
	"os"
	"testing"

	"github.com/anacrolix/torrent/bencode"
	"github.com/anacrolix/torrent/metainfo"
	infohash_v2 "github.com/anacrolix/torrent/types/infohash-v2"

	"pandl/internal/engine"
)

// 做两份同名、同长度、文件编号也相同的种子，只有分块内容不同。不启动 BT 客户端。
func cacheSample(t *testing.T, kind string, data []byte) *metainfo.MetaInfo {
	t.Helper()
	const name = "sample.bin"
	info := metainfo.Info{Name: name, PieceLength: 64 << 10}
	if kind != "v1" {
		mi := v2Torrent(t, t.TempDir(), name, map[string][]byte{name: data})
		var err error
		info, err = mi.UnmarshalInfo()
		if err != nil {
			t.Fatal(err)
		}
	}
	if kind != "v2" {
		sum := sha1.Sum(data)
		info.Length, info.Pieces = int64(len(data)), sum[:]
	}
	raw, err := bencode.Marshal(&info)
	if err != nil {
		t.Fatal(err)
	}
	return &metainfo.MetaInfo{InfoBytes: raw}
}

func TestResolveCachedIdentity(t *testing.T) {
	for _, kind := range []string{"v1", "v2", "hybrid"} {
		original := cacheSample(t, kind, []byte("one"))
		other := cacheSample(t, kind, []byte("two"))
		restored := *original
		restored.Comment = "old cache" // 磁力获取后保存的外层信息可以与原种子不同
		info, err := original.UnmarshalInfo()
		if err != nil || info.HasV1() != (kind != "v2") || info.HasV2() != (kind != "v1") {
			t.Fatalf("%s 测试种子格式不对：%v", kind, err)
		}
		// 2.7.0 对本地种子统一用 v1 编号。混合种子兼顾两个编号。
		keys := map[string]metainfo.Hash{"sha1": original.HashInfoBytes()}
		if kind != "v1" {
			h := infohash_v2.HashBytes(original.InfoBytes)
			keys["v2"] = *h.ToShort()
		}
		for label, key := range keys {
			t.Run(kind+"/"+label, func(t *testing.T) {
				m := New(t.TempDir(), nil)
				m.Close() // 全程只读写本用例的种子缓存
				raw, err := json.Marshal(taskSource{IH: key.HexString(), Files: []int{0}})
				if err != nil {
					t.Fatal(err)
				}
				r := NewResolver(m)
				for _, mi := range []*metainfo.MetaInfo{original, other, &restored} {
					if err := m.saveCached(mi, key); err != nil {
						t.Fatal(err)
					}
					before, err := os.ReadFile(m.cachePath(key))
					if err != nil {
						t.Fatal(err)
					}
					src, err := r.Resolve(context.Background(), raw, false)
					if mi != other {
						if err != nil || src == nil || src.Size != 3 || src.FileName != "sample.bin" {
							t.Fatalf("正常缓存未能恢复：%v", err)
						}
					} else if src != nil || !engine.IsPermanent(err) {
						t.Error("换成另一份同名、同大小的种子后仍能生成下载源")
					}
					if after, err := os.ReadFile(m.cachePath(key)); err != nil || !bytes.Equal(before, after) {
						t.Fatal("核对时修改了缓存")
					}
				}
			})
		}
	}
}

// 重新粘贴磁力时还没有下载任务，不能用已被替换的种子先生成列表和新任务。
func TestMagnetCachedIdentity(t *testing.T) {
	for _, kind := range []string{"v1", "v2", "hybrid"} {
		t.Run(kind, func(t *testing.T) {
			m := New(t.TempDir(), nil)
			m.Close() // 纯缓存对照，不启动 BT 客户端
			original := cacheSample(t, kind, []byte("one"))
			other := cacheSample(t, kind, []byte("two"))
			info, err := original.UnmarshalInfo()
			if err != nil {
				t.Fatal(err)
			}
			key := infoKey(original, &info)
			uri := "magnet:?xt=urn:btih:" + original.HashInfoBytes().HexString()
			if kind != "v1" {
				if kind == "v2" {
					uri = "magnet:?"
				} else {
					uri += "&"
				}
				h := infohash_v2.HashBytes(original.InfoBytes)
				uri += "xt=urn:btmh:1220" + h.HexString()
			}
			if err := m.saveCached(other, key); err != nil {
				t.Fatal(err)
			}
			reject := func(uri string) {
				t.Helper()
				path := m.cachePath(key)
				before, err := os.ReadFile(path)
				if err != nil {
					t.Fatal(err)
				}
				if got, err := m.magnetInfo(context.Background(), uri); got != nil || !engine.IsPermanent(err) {
					t.Error("打开磁力时使用了与原链接不符的缓存")
				}
				if after, err := os.ReadFile(path); err != nil || !bytes.Equal(before, after) {
					t.Fatal("拒绝错配时改写了旧缓存")
				}
			}
			reject(uri)
			original.Comment = "new comment"
			if err := m.saveCached(original, key); err != nil {
				t.Fatal(err)
			}
			if kind != "v1" {
				// v2 缓存文件名只使用前 20 字节。检查不能忽略其余字节或混合磁力的第二个编号。
				last := "0"
				if uri[len(uri)-1] == '0' {
					last = "1"
				}
				reject(uri[:len(uri)-1] + last)
			}
			if got, err := m.magnetInfo(context.Background(), uri); err != nil || !bytes.Equal(got.InfoBytes, original.InfoBytes) {
				t.Fatalf("恢复正确缓存后不能正常打开：%v", err)
			}
		})
	}
}
