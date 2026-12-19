package torrent

import (
	"context"

	"github.com/anacrolix/torrent"
)

// BytesCompleted 还包括收到但没验完的块，不能用来交付成品。
// 这里只统计 BT 库已经确认的部分。整份种子通过时，不必再遍历文件。
func verifiedSelection(ctx context.Context, t *torrent.Torrent, sel []int, size int64, stats torrent.TorrentGauges) (int64, bool, error) {
	if size == 0 || (stats.PiecesComplete == t.NumPieces() && stats.PiecesHashing == 0 && stats.PiecesQueuedForHash == 0) {
		return size, true, nil
	}
	if stats.PiecesComplete == 0 {
		return 0, false, nil
	}

	files := t.Files()
	info := t.Info()
	length := info.PieceLength
	// 普通种子全选时，除最后一块外每块等长。直接用已验块数计算，
	// 避免每半秒遍历大文件的所有块。尚未验完的快照不能判定完成。
	if len(sel) == len(files) && !info.FilesArePieceAligned() && stats.PiecesComplete < t.NumPieces() {
		done := int64(stats.PiecesComplete) * length
		if tail := size % length; tail != 0 && t.PieceState(t.NumPieces()-1).Complete {
			done -= length - tail
		}
		return done, false, nil
	}

	// 部分勾选、相邻文件共用一块或 v2 文件间有填充时，只算属于所选文件的字节。
	// 不等没选的块。逐块读状态，不为大种子分配整张状态表。
	var done int64
	complete := true
	for _, index := range sel {
		if err := ctx.Err(); err != nil {
			return 0, false, err
		}
		f := files[index]
		if f.Length() == 0 {
			continue
		}
		for i := range f.PieceIndices() {
			if i%1024 == 0 && ctx.Err() != nil {
				return 0, false, ctx.Err()
			}
			s := t.PieceState(i)
			if !s.Ok || !s.Complete || s.QueuedForHash || s.Hashing || s.Marking {
				complete = false
				continue
			}
			start := int64(i) * length
			done += min(start+length, f.Offset()+f.Length()) - max(start, f.Offset())
		}
	}
	return done, complete && done == size, nil
}
