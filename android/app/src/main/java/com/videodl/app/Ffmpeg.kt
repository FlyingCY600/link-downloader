package com.videodl.app

import android.content.Context
import android.util.Log
import java.io.File
import java.util.concurrent.CancellationException
import java.util.concurrent.TimeUnit

/**
 * 随包的 FFmpeg（libffmpeg.so，其实是个可执行文件，和网盘引擎一样装在 nativeLibraryDir；怎么编的见 tools/android_ffmpeg）。
 * 只用来换封装，不重新编码：把 HLS 下到的 TS 装成 MP4、把分开下载的画面和声音合成一个文件、从视频里取出声音。
 *
 * 系统的 MediaExtractor 每取一帧都要跨进程问一次，两小时 2.7 GB 的视频转一遍要六七分钟；FFmpeg 在自己的进程里读写，十几秒。
 *
 * 它办不成（安装包里没有这个文件、格式不认识、中途出错）就返回 false，调用的地方（[Muxer]）改用系统的办法，和以前一样。
 */
object Ffmpeg {
    private const val TAG = "videodl"
    @Volatile private var exe: File? = null

    fun attach(ctx: Context) {
        exe = File(ctx.applicationInfo.nativeLibraryDir, "libffmpeg.so").takeIf { it.isFile }
    }

    /** 画面和声音各一个文件，合成一个。webm：VP9 + Opus 装成 WebM */
    fun merge(video: File, audio: File, out: File, webm: Boolean, isCancelled: () -> Boolean, onProgress: (Float) -> Unit = {}): Boolean {
        val streams = probe(video) ?: return false
        val codec = videoCodec(streams) ?: return false
        return run(listOf("-i", video.path, "-i", audio.path, "-map", "0:v:0", "-map", "1:a:0", "-c", "copy") +
            container(codec, webm), out, isCancelled, Watch(duration(streams), video.length() + audio.length(), !webm, onProgress))
    }

    /** 一个文件里的画面和声音原样装进 MP4（没有声音也行）。audioOnly：只要声音，装成 M4A */
    fun remux(input: File, out: File, audioOnly: Boolean, isCancelled: () -> Boolean, onProgress: (Float) -> Unit = {}): Boolean {
        val streams = probe(input) ?: return false
        if (audioOnly) {
            // 只取 AAC：别的声音装进 M4A 不少手机放不了，交给系统的办法去说「暂不支持」
            if (audioCodec(streams) != "aac") return false
            // 只要声音：写出来的比原文件小得多，按大小估不了进度，只按时间
            return run(listOf("-i", input.path, "-vn", "-map", "0:a:0", "-c", "copy", "-movflags", "+faststart", "-f", "ipod"),
                out, isCancelled, Watch(duration(streams), 0, false, onProgress))
        }
        val codec = videoCodec(streams) ?: return false
        return run(listOf("-i", input.path, "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy") + container(codec, false),
            out, isCancelled, Watch(duration(streams), input.length(), true, onProgress))
    }

    /**
     * 怎么知道干到哪了。seconds：片子多长（FFmpeg 不知道是 0）；bytes：写出来大概多大（不知道是 0）；
     * tail：写完以后还要把索引挪到文件开头（MP4 的 faststart，整个文件再过一遍，这一步它不报进度）
     */
    private class Watch(val seconds: Double, val bytes: Long, val tail: Boolean, val report: (Float) -> Unit)

    /** 挪索引那一遍大约占整个过程的这么多（实测红米 13%、一加 24%、电脑 26%） */
    private const val TAIL = 0.2f

    /** [probe] 的结果里写的时长（「Duration: 01:18:02.50」）换成秒；没写（N/A）是 0 */
    internal fun duration(streams: String): Double =
        Regex("""Duration: (\d+):(\d\d):(\d\d(?:\.\d+)?)""").find(streams)?.destructured
            ?.let { (h, m, s) -> h.toInt() * 3600 + m.toInt() * 60 + s.toDouble() } ?: 0.0

    /**
     * FFmpeg 每半秒往进度文件里添一段（out_time_us=已经写到片子的第几微秒、total_size=已经写了多少字节）→ 干到百分之几。
     * 优先按时间（只取声音时大小对不上）；不知道片子多长才按大小。两样都不知道是 0
     */
    internal fun fraction(progress: String, seconds: Double, bytes: Long): Float {
        fun last(key: String) = Regex("""(?m)^$key=(\d+)\s*$""").findAll(progress).lastOrNull()?.groupValues?.get(1)?.toDoubleOrNull()
        val byTime = last("out_time_us")?.takeIf { seconds > 0 }?.let { it / 1e6 / seconds }
        val bySize = last("total_size")?.takeIf { bytes > 0 }?.let { it / bytes }
        return (byTime ?: bySize ?: 0.0).coerceIn(0.0, 1.0).toFloat()
    }

    /**
     * faststart：索引放到文件开头，传到别处边下边放、相册里生成缩略图都不用先读到文件末尾。
     * H.265 标成 hvc1：系统的 MediaMuxer 一直是这么标的，苹果的设备和一些播放器只认这个，不认 FFmpeg 默认的 hev1。
     */
    private fun container(videoCodec: String, webm: Boolean) =
        if (webm) listOf("-f", "webm")
        else (if (videoCodec == "hevc") listOf("-tag:v", "hvc1") else emptyList()) + listOf("-movflags", "+faststart", "-f", "mp4")

    private fun videoCodec(file: File) = probe(file)?.let(::videoCodec)

    /** [probe] 的结果里第一条画面是什么编码（h264、hevc、vp9…）；没有画面是 null */
    internal fun videoCodec(streams: String) = Regex("""Stream #0:\d+[^\n]*?: Video: (\w+)""").find(streams)?.groupValues?.get(1)

    internal fun audioCodec(streams: String) = Regex("""Stream #0:\d+[^\n]*?: Audio: (\w+)""").find(streams)?.groupValues?.get(1)

    /** FFmpeg 认出来的各条轨道（它打印的原话）；用不了 FFmpeg 或者它不认识这个文件是 null */
    private fun probe(file: File): String? {
        val bin = exe ?: return null
        return runCatching {
            val p = ProcessBuilder(bin.path, "-hide_banner", "-nostdin", "-i", file.path).redirectErrorStream(true).start()
            try {
                val text = p.inputStream.bufferedReader().use { it.readText() }       // 没给输出文件：打印完轨道就退出
                p.waitFor()
                text.takeIf { "Stream #0:" in it }
            } finally {
                p.destroy()
            }
        }.onFailure { Log.w(TAG, "FFmpeg 启动不了", it) }.getOrNull()
    }

    /** 办成了返回 true。没办成：删掉写了一半的 [out]，返回 false。取消：抛 CancellationException（[out] 由调用方删掉） */
    private fun run(args: List<String>, out: File, isCancelled: () -> Boolean, watch: Watch): Boolean {
        val bin = exe ?: return false
        val log = File(out.path + ".fflog")          // 它说的话存到文件里：不及时读走的话，话一多它会卡住等
        val steps = File(out.path + ".ffprog")       // 它干到哪了：每半秒往这里添一段
        val began = System.currentTimeMillis()
        val proc = try {
            ProcessBuilder(listOf(bin.path, "-hide_banner", "-nostdin", "-nostats", "-loglevel", "error", "-progress", steps.path, "-y") +
                args + out.path).redirectErrorStream(true).redirectOutput(log).start()
        } catch (e: Exception) {
            Log.w(TAG, "FFmpeg 启动不了", e)
            log.delete()
            return false
        }
        try {
            while (!proc.waitFor(200, TimeUnit.MILLISECONDS)) {
                if (isCancelled()) throw CancellationException("已取消")
                // 进度没动也照报：最后挪索引那一步靠这个接着倒数
                watch.report(fraction(tail(steps), watch.seconds, watch.bytes) * (if (watch.tail) 1 - TAIL else 1f))
            }
            if (isCancelled()) throw CancellationException("已取消")
            val ok = proc.exitValue() == 0 && out.length() > 0
            if (!ok) {
                Log.w(TAG, "FFmpeg 没办成（${proc.exitValue()}），改用系统的办法：" + runCatching { log.readText().takeLast(600) }.getOrDefault(""))
                out.delete()
            } else {
                Log.i(TAG, "FFmpeg 换封装 ${out.length() shr 20} MB，用时 ${System.currentTimeMillis() - began} 毫秒")
            }
            return ok
        } finally {
            if (proc.isAlive) {              // 取消了，或者等的时候线程被打断
                proc.destroyForcibly()
                runCatching { proc.waitFor(5, TimeUnit.SECONDS) }
            }
            log.delete()
            steps.delete()
        }
    }

    /** 文件最后一小段（进度文件越写越长，只看结尾） */
    private fun tail(file: File, bytes: Int = 600): String = runCatching {
        java.io.RandomAccessFile(file, "r").use { f ->
            f.seek(maxOf(0L, f.length() - bytes))
            ByteArray(minOf(bytes.toLong(), f.length()).toInt()).also(f::readFully).decodeToString()
        }
    }.getOrDefault("")
}
