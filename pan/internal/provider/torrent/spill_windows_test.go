//go:build windows

package torrent

import (
	"bytes"
	"os"
	"path/filepath"
	"testing"
	"unsafe"

	"github.com/anacrolix/torrent/metainfo"
	"golang.org/x/sys/windows"
)

func TestSpillSparseFallback(t *testing.T) {
	for _, err := range []error{nil, windows.ERROR_INVALID_FUNCTION, windows.ERROR_NOT_SUPPORTED, windows.ERROR_INVALID_PARAMETER} {
		if got := spillSparseResult(err); got != nil {
			t.Errorf("不支持稀疏文件时应允许继续普通写入：%v", got)
		}
	}
	for _, err := range []error{windows.ERROR_DISK_FULL, windows.ERROR_INVALID_HANDLE, windows.ERROR_IO_DEVICE} {
		if got := spillSparseResult(err); got != err {
			t.Errorf("磁盘或句柄错误被掩盖：%v，得到 %v", err, got)
		}
	}
}

// 只勾选小文件。它的首块还含有前一个未选文件的尾部，必须按真实偏移写入和读取。
func TestSpillAllocatesOnlyBoundary(t *testing.T) {
	const offset, tail, selected = 4 << 20, 1200, 4096
	info := metainfo.Info{Name: "sample", PieceLength: 16 << 10, Files: []metainfo.FileInfo{
		{Path: []string{"large.bin"}, Length: offset + tail},
		{Path: []string{"small.bin"}, Length: selected},
	}}
	dst := t.TempDir()
	_, rel := layout(&info, dst)
	w, err := planWork(dst, &info, []int{1}, rel)
	if err != nil {
		t.Fatal(err)
	}
	defer w.cleanup()
	keep := filepath.Join(dst, rel(0))
	if err := os.WriteFile(keep, []byte("keep"), 0600); err != nil {
		t.Fatal(err)
	}
	small := filepath.Join(dst, rel(1))
	if err := os.WriteFile(small, nil, 0600); err != nil {
		t.Fatal(err)
	}
	writers := &fileWriters{work: w, open: map[int]*os.File{}, index: info.FileSegmentsIndex()}
	p := checkedPiece{writers: writers, offset: offset}
	payload := bytes.Repeat([]byte{17}, tail+selected)
	n, writeErr := p.WriteAt(payload, 0)
	if err := writers.close(); err != nil {
		t.Fatal(err)
	}
	if writeErr != nil || n != len(payload) {
		t.Fatalf("边界分块只写入 %d 字节：%v", n, writeErr)
	}
	checkSeedFile(t, small, payload[tail:])
	checkSeedFile(t, keep, []byte("keep"))

	spill, err := os.Open(filepath.Join(w.root, w.names[0]))
	if err != nil {
		t.Fatal(err)
	}
	defer spill.Close()
	buf := make([]byte, tail+1)
	if _, err := spill.ReadAt(buf, offset-1); err != nil || buf[0] != 0 || !bytes.Equal(buf[1:], payload[:tail]) {
		t.Fatalf("未选文件的尾部或偏移不正确：%v", err)
	}
	h := windows.Handle(spill.Fd())
	var flags uint32
	if err := windows.GetVolumeInformationByHandle(h, nil, 0, nil, nil, &flags, nil, 0); err != nil {
		t.Fatal(err)
	}
	if flags&windows.FILE_SUPPORTS_SPARSE_FILES == 0 {
		t.Log("当前卷不支持稀疏文件，普通写入已通过")
		return
	}
	// FILE_STANDARD_INFO 的前两个 64 位字段分别是实际占用、逻辑长度。
	var data [3]uint64
	if err := windows.GetFileInformationByHandleEx(h, windows.FileStandardInfo, (*byte)(unsafe.Pointer(&data)), uint32(unsafe.Sizeof(data))); err != nil {
		t.Fatal(err)
	}
	allocation, size := data[0], data[1]
	t.Logf("未选件仅写尾部 %d 字节，逻辑长度 %d，实际分配 %d", tail, size, allocation)
	if size != offset+tail || allocation >= offset {
		t.Error("未选件的前置空洞占用了磁盘空间")
	}
}
