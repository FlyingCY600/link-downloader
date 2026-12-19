package torrent

import (
	"errors"
	"path/filepath"
	"strconv"
	"strings"

	"github.com/anacrolix/torrent/metainfo"
	"github.com/anacrolix/torrent/storage"

	"pandl/internal/engine"
	"pandl/internal/fsutil"
)

// FilePathMaker 只收到文件信息。按原始分量编码，不能把单项 "a/b" 和两级 "a"、"b" 当成同一个文件。
func originalPath(f *metainfo.FileInfo) string {
	var b strings.Builder
	for _, part := range f.BestPath() {
		b.WriteString(strconv.Itoa(len(part)))
		b.WriteByte(':')
		b.WriteString(part)
	}
	return b.String()
}

func indexFiles(files []metainfo.FileInfo) (map[string]int, error) {
	index := make(map[string]int, len(files))
	for i := range files {
		f := &files[i]
		key := originalPath(f)
		if key == "" && len(files) > 1 {
			return nil, engine.Permanent(errors.New("种子里有文件缺少路径，无法安全保存"))
		}
		if prev, ok := index[key]; ok {
			// BEP 47 允许同长度的填充文件同名，按各自的位置另存。
			other := &files[prev]
			if !strings.ContainsRune(other.Attr, 'p') || !strings.ContainsRune(f.Attr, 'p') || f.Length != other.Length || f.Length <= 0 {
				return nil, engine.Permanent(errors.New("种子里有重复的文件路径，无法安全区分，请换一个种子"))
			}
			key += "#" + strconv.FormatInt(f.TorrentOffset, 10)
		}
		index[key] = i
	}
	return index, nil
}

func filePathMaker(index map[string]int, rel func(int) string) storage.FilePathMaker {
	return func(o storage.FilePathMakerOpts) string {
		key := originalPath(o.File)
		if strings.ContainsRune(o.File.Attr, 'p') {
			if i, ok := index[key+"#"+strconv.FormatInt(o.File.TorrentOffset, 10)]; ok {
				return rel(i)
			}
		}
		if i, ok := index[key]; ok {
			return rel(i)
		}
		return "" // 元数据不一致时让存储库拒绝目录本身，不能回退到编号 0。
	}
}

// 每个原始目录单独分配名字。两端均忽略大小写，原始目录名称不同的不能合并。
type torrentDir struct {
	reserved string
	name     string
	children map[string]*torrentDir
	names    map[string]bool // false 为原名预留，true 已分配
	next     map[string]int
}

func newTorrentDir(reserved string) *torrentDir {
	return &torrentDir{reserved: reserved, children: map[string]*torrentDir{}, names: map[string]bool{}}
}

func nameKey(s string) string { return strings.ToUpper(strings.ToLower(s)) }

func (d *torrentDir) reserve(raw string, file bool) string {
	name := fsutil.SanitizeName(raw)
	stem, _, _ := strings.Cut(name, ".")
	switch nameKey(strings.TrimRight(stem, " ")) {
	case "CONIN$", "CONOUT$", "COM¹", "COM²", "COM³", "LPT¹", "LPT²", "LPT³":
		name = "_" + name
	}
	key := nameKey(name)
	d.names[key] = false
	if file {
		d.names[key+".PART"] = false
	}
	return name
}

func (d *torrentDir) assign(name string, file bool) string {
	key := nameKey(name)
	if d.names[key] || file && d.names[key+".PART"] {
		if d.next == nil {
			d.next = map[string]int{}
		}
		original := key
		ext := filepath.Ext(name)
		if !file || ext == name {
			ext = ""
		}
		base := strings.TrimSuffix(name, ext)
		for {
			d.next[original]++
			name = base + " (" + strconv.Itoa(d.next[original]) + ")" + ext
			key = nameKey(name)
			_, taken := d.names[key]
			_, partTaken := d.names[key+".PART"]
			if !taken && (!file || !partTaken) {
				break
			}
		}
	}
	d.names[key] = true
	if file {
		d.names[key+".PART"] = true
	}
	return name
}

// 完整种子的文件顺序决定最终名字，与选择顺序、磁盘现状或重开次数无关。
// 先为所有原名和旧任务的 .part 预留位置，防止新编号占用后面原本正常的路径。
func mappedPaths(files []metainfo.FileInfo) []string {
	root := newTorrentDir("")
	paths := make([]string, len(files))
	for i, f := range files {
		d := root
		parts := f.BestPath()
		for j, raw := range parts {
			if j == len(parts)-1 {
				paths[i] = d.reserve(raw, true)
				break
			}
			if d.children[raw] == nil {
				d.children[raw] = newTorrentDir(d.reserve(raw, false))
			}
			d = d.children[raw]
		}
	}
	for i, f := range files {
		d := root
		parts := f.BestPath()
		out := make([]string, len(parts))
		for j, raw := range parts {
			if j == len(parts)-1 {
				out[j] = d.assign(paths[i], true)
				break
			}
			child := d.children[raw]
			if child.name == "" {
				child.name = d.assign(child.reserved, false)
			}
			out[j], d = child.name, child
		}
		paths[i] = filepath.Join(out...)
	}
	return paths
}
