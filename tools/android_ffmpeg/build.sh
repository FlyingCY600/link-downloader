#!/bin/bash
# 编译安卓版随包的 FFmpeg（arm64，一个可执行文件，装进安装包时叫 libffmpeg.so）。
#
# 只做「换封装」：把分片视频（TS）装成 MP4、把分开下载的画面和声音合成一个文件，都不重新编码。
# 所以编码器、滤镜、网络一概不编进去，也不开 --enable-gpl / --enable-nonfree：成品按 LGPL-2.1-or-later 分发。
# 解码器留了几个常见的：不是用来解码，是 FFmpeg 认文件时要靠它读出采样率这些参数（少了 AAC 的，TS 里的声音就报「sample rate not set」）。
#
# 在 MSYS2 的 MSYS 环境里运行（要有 make、diffutils）：
#   bash tools/android_ffmpeg/build.sh <FFmpeg 源码包 .tar.xz> <安卓 NDK 目录> <输出目录>
# 输出：<输出目录>/libffmpeg.so 和 build-info.txt（版本、配置、编译器、摘要）。
set -euo pipefail
SRC_TAR=$(cygpath -u "$1"); NDK=$(cygpath -m "$2"); OUT=$(cygpath -u "$3")
API=29                                  # 和安装包的 minSdk 一致
WORK="$OUT/work"; rm -rf "$WORK"; mkdir -p "$WORK" "$OUT"
tar -xf "$SRC_TAR" -C "$WORK"
cd "$WORK"/ffmpeg-*/
TC="$NDK/toolchains/llvm/prebuilt/windows-x86_64"
CONFIG=(
  --target-os=android --arch=aarch64 --cpu=armv8-a --enable-cross-compile
  --cc="$TC/bin/clang.exe --target=aarch64-linux-android$API"
  --cxx="$TC/bin/clang++.exe --target=aarch64-linux-android$API"
  --ar="$TC/bin/llvm-ar.exe" --nm="$TC/bin/llvm-nm.exe" --ranlib="$TC/bin/llvm-ranlib.exe" --strip="$TC/bin/llvm-strip.exe"
  --sysroot="$TC/sysroot"
  --extra-cflags="-fPIE -ffunction-sections -fdata-sections"
  --extra-ldflags="-pie -Wl,--gc-sections -Wl,-z,max-page-size=16384"
  --disable-shared --enable-static --enable-pic --enable-small --disable-debug --disable-doc
  --disable-autodetect --disable-network --disable-everything
  --disable-ffplay --disable-ffprobe --disable-avdevice --disable-swscale
  --enable-ffmpeg
  --enable-protocol=file,pipe
  --enable-demuxer=mpegts,mov,matroska,aac,mp3,flac,ogg,flv,h264,hevc,concat
  --enable-muxer=mp4,mov,ipod,matroska,webm,adts,mp3,flac,ogg,opus,mpegts
  --enable-parser=h264,hevc,aac,aac_latm,mpegaudio,ac3,opus,vorbis,flac,vp9,av1,mpeg4video
  --enable-decoder=aac,aac_latm,mp3,ac3,eac3,opus,vorbis,flac,h264,hevc,vp9,mpeg4
  --enable-bsf=aac_adtstoasc,h264_mp4toannexb,hevc_mp4toannexb,extract_extradata,vp9_superframe,vp9_superframe_split,av1_frame_merge
)
./configure "${CONFIG[@]}" > "$OUT/configure.log" 2>&1 || { tail -30 "$OUT/configure.log"; tail -40 ffbuild/config.log; exit 1; }
make -j"$(nproc)" > "$OUT/make.log" 2>&1 || { tail -40 "$OUT/make.log"; exit 1; }
cp ffmpeg "$OUT/libffmpeg.so"
"$TC/bin/llvm-strip.exe" "$(cygpath -m "$OUT/libffmpeg.so")"
{
  echo "FFmpeg $(cat RELEASE 2>/dev/null || cat VERSION)"
  echo "源码包 sha256: $(sha256sum "$SRC_TAR" | cut -c1-64)"
  echo "NDK: $(grep Pkg.Revision "$NDK/source.properties" | cut -d= -f2 | tr -d ' \r')，API $API，arm64-v8a"
  echo "许可: $(grep -m1 '^License:' "$OUT/configure.log" | cut -d' ' -f2-)"
  echo "配置: ${CONFIG[*]}"
  echo "libffmpeg.so sha256: $(sha256sum "$OUT/libffmpeg.so" | cut -c1-64)，$(stat -c %s "$OUT/libffmpeg.so") 字节"
} | sed "s#$TC#<NDK 工具链>#g" > "$OUT/build-info.txt"
cat "$OUT/build-info.txt"
