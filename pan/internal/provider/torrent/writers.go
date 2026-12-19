package torrent

import (
	"context"
	"errors"
	"io"
	"os"
	"path/filepath"
	"sync"

	"github.com/anacrolix/torrent/metainfo"
	"github.com/anacrolix/torrent/segments"
	"github.com/anacrolix/torrent/storage"
)

// 下载可能等很久才等到第一个节点。即使路径分配时确认过归属，
// 写入也必须核对实际打开的句柄，此后沿用该句柄，不能按名字重新截断。
type guardedStorage struct {
	storage.ClientImpl
	work *workFiles
}

func (s guardedStorage) OpenTorrent(ctx context.Context, info *metainfo.Info, key metainfo.Hash) (storage.TorrentImpl, error) {
	impl, err := s.ClientImpl.OpenTorrent(ctx, info, key)
	if err != nil {
		return impl, err
	}
	writers := &fileWriters{work: s.work, open: make(map[int]*os.File), index: info.FileSegmentsIndex()}
	files := info.UpvertedFiles()
	writers.remaining = make([]int, len(files))
	for i, f := range files {
		if f.Length > 0 {
			writers.remaining[i] = f.EndPieceIndex(info.PieceLength) - f.BeginPieceIndex(info.PieceLength)
		}
	}
	piece, closeTorrent, closeWriters := impl.Piece, impl.Close, impl.CloseWriters
	impl.Piece = func(p metainfo.Piece) storage.PieceImpl {
		return &checkedPiece{PieceImpl: piece(p), writers: writers, offset: p.Offset(), length: info.PieceLength}
	}
	impl.CloseWriters = func() error { return errors.Join(writers.flush(), closeWriters()) }
	impl.Close = func() error { return errors.Join(writers.close(), closeTorrent()) }
	return impl, nil
}

type fileWriters struct {
	mu        sync.Mutex
	work      *workFiles
	open      map[int]*os.File
	index     segments.Index
	remaining []int
	closed    bool
}

func (w *fileWriters) close() error {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.closed = true
	return w.closeHandles()
}

func (w *fileWriters) flush() error {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.closeHandles()
}

func (w *fileWriters) closeHandles() error {
	var err error
	for i, h := range w.open {
		err = errors.Join(err, h.Close())
		delete(w.open, i)
	}
	return err
}

type checkedPiece struct {
	storage.PieceImpl
	writers        *fileWriters
	offset, length int64
}

func (w *workFiles) relative(i int) string {
	if w.single {
		return ""
	}
	return w.rel(i)
}

// 最后一块过验即关闭本文件的写句柄。Windows 的修改时间可能要到这时才更新。
// 等其他文件下完再记，会把期间的外部修改也当成本任务写入。
func (p *checkedPiece) MarkComplete() error {
	err := p.PieceImpl.MarkComplete()
	w := p.writers
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.closed {
		return os.ErrClosed
	}
	for i, e := range w.index.LocateIter(segments.Extent{Start: p.offset, Length: p.length}) {
		if e.Length == 0 || w.remaining[i] <= 0 {
			continue
		}
		w.remaining[i]--
		if w.remaining[i] != 0 {
			continue
		}
		var closeErr error
		if h, ok := w.open[i]; ok {
			delete(w.open, i)
			closeErr = h.Close()
		}
		path := filepath.Join(w.work.root, w.work.names[i])
		if _, spill := w.work.owned[path]; spill {
			continue
		}
		st, statErr := os.Lstat(path)
		if statErr != nil || closeErr != nil || err != nil {
			st = nil
		}
		w.work.guard.Seal(w.work.relative(i), st)
	}
	return err
}

func (p *checkedPiece) WriteTo(dst io.Writer) (int64, error) {
	if src, ok := p.PieceImpl.(io.WriterTo); ok {
		return src.WriteTo(dst)
	}
	return io.Copy(dst, io.NewSectionReader(p.PieceImpl, 0, 1<<62))
}

func (p *checkedPiece) WriteAt(b []byte, off int64) (int, error) {
	w := p.writers
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.closed {
		return 0, os.ErrClosed
	}
	n := 0
	for i, e := range w.index.LocateIter(segments.Extent{Start: p.offset + off, Length: int64(len(b))}) {
		if e.Length == 0 {
			continue
		}
		h := w.open[i]
		if h == nil {
			// 大批种子不应耗尽手机的文件句柄。
			if len(w.open) >= 64 {
				for old, file := range w.open {
					delete(w.open, old)
					if err := file.Close(); err != nil {
						return n, err
					}
					break
				}
			}
			path := filepath.Join(w.work.root, w.work.names[i])
			var err error
			h, err = os.OpenFile(path, os.O_RDWR, 0)
			if err != nil {
				return n, err
			}
			if !w.work.accept(i, h) {
				h.Close()
				return n, errors.New("种子临时文件已被替换，已停止写入")
			}
			if _, spill := w.work.owned[path]; !spill && w.work.guard != nil {
				w.work.guard.BeginWrite(w.work.relative(i))
			}
			w.open[i] = h
		}
		count, err := h.WriteAt(b[:e.Length], e.Start)
		n += count
		if err != nil {
			return n, err
		}
		if int64(count) != e.Length {
			return n, io.ErrShortWrite
		}
		b = b[count:]
	}
	if len(b) != 0 {
		return n, io.ErrShortWrite
	}
	return n, nil
}
