package com.videodl.app

import android.media.MediaCodec
import android.media.MediaExtractor
import android.media.MediaFormat
import android.media.MediaMuxer
import android.os.Build
import java.io.File
import java.nio.ByteBuffer
import java.util.concurrent.CancellationException

/**
 * 换封装（不重新编码）：
 * - 合并分开下载的视频流和音频流（B站、YouTube 高清）
 * - 把 HLS 下载得到的 MPEG-TS 重新封装成标准 MP4（电脑版由 ffmpeg 自动完成）
 *
 * 先交给随包的 [Ffmpeg]（快得多）；它办不成，或者是要另外处理标记的杜比视界、两个带接缝的 TS，才用这里系统自带的
 * MediaExtractor + MediaMuxer。
 */
object Muxer {
    /**
     * 要写进文件的一条轨道。[timeless]：文件里不写时间的声音（ADTS）；[ts]：MPEG-TS。
     *
     * HLS 里片头、广告和正片是分别做好、拼在一起放的（播放列表里有 #EXT-X-DISCONTINUITY），每一段的时间各自从头算。
     * 拼成一个 TS 文件后，时间读着读着会跳回 0，MediaMuxer 见到时间倒退就报错，整个视频存不下来（TED 全站都是）。
     * 这里把后一段接在前一段后面。画面和声音共用一张接缝表 [joints]（第几个接缝后面的时间要加多少）：各接各的话，
     * 每段画面和声音的长短总差几十毫秒，接缝一多，声音和画面就错开了。
     */
    private class Source(val extractor: MediaExtractor, val track: Int, val video: Boolean, val aac: Boolean, val timeless: Boolean,
                         val ts: Boolean, private val joints: MutableList<Long>) {
        var done = false
        /** 这条轨道的时间先减去多少 */
        var base = 0L
        /** 现在这一帧写进文件的时间（微秒） */
        var time = 0L
            private set
        private var last = -1L          // 已经写进去的最晚一帧（画面有 B 帧，不一定是刚写的那一帧）
        private var prev = -1L          // 刚写的那一帧
        private var step = 0L           // 一帧多长
        private var seen = -1L          // 这一段里见过的最晚的原始时间
        private var passed = 0          // 过了几个接缝
        private var own = 0L            // 和别的轨道对不上时，自己再加多少

        /** 看下一帧是什么时间；没有了就把 [done] 设成 true */
        fun load() {
            if (extractor.sampleTrackIndex < 0) {
                done = true
                return
            }
            val raw = extractor.sampleTime - base
            // 画面只在关键帧处看：B 帧的时间本来就有前有后，而新的一段一定从关键帧开始
            val sure = !video || extractor.sampleFlags and MediaExtractor.SAMPLE_FLAG_SYNC != 0
            if (ts && last >= 0 && sure && (raw < seen - (if (video) 0 else 1000) || raw > seen + GAP)) {
                val want = last + step                          // 紧接着前一段
                if (passed == joints.size) {
                    joints += want - raw - own
                } else {
                    val t = raw + joints[passed] + own          // 别的轨道已经过了这个接缝
                    if (Math.abs(t - want) > 1_000_000) own += want - t             // 差得太多，不是同一个接缝：自己接自己的
                    else if (video && t <= last) joints[passed] += want - t         // 画面不能重叠：整个接缝往后挪一点，声音跟着挪
                }
                passed++
                seen = raw
            }
            seen = maxOf(seen, raw)
            time = raw + (if (passed > 0) joints[passed - 1] else 0) + own
        }

        /** 这个时间的一帧要不要写。TS 的声音在接缝处可能和前一段重叠几帧：时间必须一直往后，重叠的不要。
         *  声音比画面早开始的（ffmpeg 做的 HLS 都这样，早 23 毫秒），系统把开头负的时间算成 0，第二批声音的第一帧就几乎和
         *  前一帧叠在一起：只晚十几微秒，MediaMuxer 取整以后当成时间倒退，整个视频存不成 MP4。所以至少要晚半帧 */
        fun fits(at: Long) = !ts || video || last < 0 || at > last + step / 2

        /** 写好了一帧。[length]：这一帧多长（微秒），不知道就不写，从前后两帧的间隔看 */
        fun wrote(at: Long, length: Long = 0) {
            if (length > 0) step = length
            else if (prev >= 0) Math.abs(at - prev).let { if (it > 1000 && (step == 0L || it < step)) step = it }
            prev = at
            last = maxOf(last, at)
        }

        private companion object {
            const val GAP = 10_000_000L         // 时间突然往后跳这么多也算接缝（和 ffmpeg 一样，10 秒）
        }
    }

    /** webm = true：VP9 + Opus 合并成 WebM（MP4 装不了 VP9）。返回要告诉用户的话（没有就是空的） */
    fun merge(video: File, audio: File, out: File, webm: Boolean = false, isCancelled: () -> Boolean = { false },
              onProgress: (Float) -> Unit = {}): String {
        val join = { mux(listOf(video to "video/", audio to "audio/"), out, webm = webm, isCancelled = isCancelled, onProgress = onProgress) }
        val dolby = if (webm) null else DolbyVision.find(video)
        if (dolby == null) {
            // 画面和声音各是一个带接缝的 TS（TED）：FFmpeg 两个文件各接各的，接缝一多声音和画面会一点点错开，还是用这里共用接缝表的办法
            if (isMpegTs(video) || isMpegTs(audio) || !Ffmpeg.merge(video, audio, out, webm, isCancelled, onProgress)) join()
            return ""
        }
        val playable = MediaCaps.hasDecoder(DolbyVision.MIME)
        // 手机放不了杜比视界、画面本身又是正常的 HDR：不要标记，存成普通 HDR。
        // 系统播放器看到标记就只找杜比视界解码器，找不到就放不出来（安卓 12～15 都这样），不会自己改用 H.265 放
        if (!playable && dolby.compatible) {
            dolby.hidden(video, join)
            return "这台手机不支持杜比视界，已自动存成普通 HDR"
        }
        val note = if (playable) "" else "这台手机不支持杜比视界，可能放不出来或颜色不对；想在手机上看，请下载 HDR 或普通版本"
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {      // 安卓 13 起系统自己会合并杜比视界
            try {
                join()
                return note
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                out.delete()                       // 个别手机的系统不支持：用旧系统的办法再试一次
            }
        }
        dolby.hidden(video, join)
        return if (runCatching { dolby.restore(out) }.isSuccess) note else "杜比视界标记没写进去，已存成普通 HDR"
    }

    /** 把一个文件里的视频轨和音频轨原样装进 MP4。audioOnly：文件里只有声音 */
    fun remux(input: File, out: File, audioOnly: Boolean = false, isCancelled: () -> Boolean = { false }, onProgress: (Float) -> Unit = {}) {
        if (Ffmpeg.remux(input, out, audioOnly, isCancelled, onProgress)) return
        mux(if (audioOnly) listOf(input to "audio/") else listOf(input to "video/", input to "audio/"), out,
            audioOptional = !audioOnly, isCancelled = isCancelled, onProgress = onProgress)
    }

    /** 文件实际是不是 MPEG-TS（HLS 下载的常见结果，常常名字叫 .mp4）：每 188 字节一个 0x47 同步字节 */
    fun isMpegTs(file: File): Boolean = runCatching {
        file.inputStream().use { s ->
            val b = ByteArray(188 * 3 + 1)
            s.read(b) == b.size && b[0] == 0x47.toByte() && b[188] == 0x47.toByte() && b[376] == 0x47.toByte()
        }
    }.getOrDefault(false)

    /** 只有声音的 AAC 流（ADTS，HLS 里单独放的声音常见）：没有外壳，里面不写时间，系统一律从 0 开始算 */
    private fun isAdts(file: File): Boolean = runCatching {
        file.inputStream().use { it.read() == 0xFF && it.read() and 0xF6 == 0xF0 }
    }.getOrDefault(false)

    private val ADTS_RATES = intArrayOf(96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350)

    /**
     * TS 里的 AAC 声音：系统一次读出来的是好几帧粘在一起、每帧前面还带着 ADTS 头。MP4 里一个样本只能是一帧、不能带头：
     * 原样写进去的话 VLC 这类自带解码器的播放器能放，系统播放器、相册、微信里却完全没有声音。
     * 返回每一帧在 [b] 里的 (位置, 长度) 和一帧的时长（微秒）；不是这种数据返回 null。
     */
    private fun adtsFrames(b: ByteBuffer, size: Int): Pair<List<Pair<Int, Int>>, Long>? {
        fun u(i: Int) = b.get(i).toInt() and 0xFF
        val frames = ArrayList<Pair<Int, Int>>()
        var us = 0L
        var i = 0
        while (i + 7 <= size && u(i) == 0xFF && u(i + 1) and 0xF6 == 0xF0) {
            val len = (u(i + 3) and 3 shl 11) or (u(i + 4) shl 3) or (u(i + 5) shr 5)
            val head = if (u(i + 1) and 1 == 1) 7 else 9
            val rate = ADTS_RATES.getOrNull(u(i + 2) shr 2 and 15) ?: break
            if (len <= head || i + len > size) break            // 最后一帧不完整（流本身坏了）：前面的照样要
            frames += i + head to len - head
            us = 1024_000_000L / rate
            i += len
        }
        return if (frames.isEmpty()) null else frames to us
    }

    /**
     * isCancelled：每写几十个样本问一次，用户点了「取消」就停下（抛 CancellationException，输出文件由调用方删掉）。
     *
     * 画面和声音在同一个文件里（TS 转 MP4、从视频里提取声音）时只开一个读取器，一趟读完。各开一个的话，每个读取器只取自己
     * 那条轨道，系统的 TS 读取器会把没人取的另一条一直攒在内存里：「只取声音」的那个攒下整部画面，两小时的视频攒到几个 GB，
     * 系统就把读取进程结束掉。这时接口不报错，只说「没有更多样本」，和读完了一模一样，成品就只剩前一半（见 [alive]）。
     */
    private fun mux(inputs: List<Pair<File, String>>, out: File, audioOptional: Boolean = false, webm: Boolean = false,
                    isCancelled: () -> Boolean = { false }, onProgress: (Float) -> Unit = {}) {
        val muxer = MediaMuxer(out.path, if (webm) MediaMuxer.OutputFormat.MUXER_OUTPUT_WEBM
                                         else MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4)
        val extractors = mutableListOf<MediaExtractor>()
        val sources = mutableListOf<Source>()
        val joints = mutableListOf<Long>()
        var maxSize = 2 * 1024 * 1024
        val shared = inputs.all { it.first == inputs[0].first }
        val byTrack = HashMap<Int, Source>()          // 共用一个读取器时：读取器里的第几条轨道 → 写到哪
        // 干到哪了：知道片子多长就按时间，不知道（有的 TS）按读了多少字节
        var durationUs = 0L
        val totalBytes = inputs.map { it.first }.distinct().sumOf { it.length() }.coerceAtLeast(1L)
        var readBytes = 0L
        try {
            for ((file, prefix) in inputs) {
                val ex = extractors.firstOrNull().takeIf { shared } ?: MediaExtractor().also {
                    extractors += it
                    try {
                        it.setDataSource(file.path)
                    } catch (e: Exception) {
                        if (inputs.size == 1) error("视频损坏或格式不支持，无法提取声音")
                        throw e
                    }
                }
                val idx = (0 until ex.trackCount).firstOrNull {
                    ex.getTrackFormat(it).getString(MediaFormat.KEY_MIME)?.startsWith(prefix) == true
                }
                if (idx == null) {
                    if (inputs.size == 1) error("没有找到可提取的音轨")
                    if (prefix == "audio/" && audioOptional) continue      // 没有声音的视频（如 GIF 转的）
                    error("${file.name} 里没有找到 $prefix 轨道")
                }
                ex.selectTrack(idx)
                val format = ex.getTrackFormat(idx)
                if (inputs.size == 1 && format.getString(MediaFormat.KEY_MIME) != MediaFormat.MIMETYPE_AUDIO_AAC) {
                    error("暂不支持提取这种声音，只能提取 AAC 音轨")
                }
                if (format.containsKey(MediaFormat.KEY_MAX_INPUT_SIZE)) {
                    maxSize = maxOf(maxSize, format.getInteger(MediaFormat.KEY_MAX_INPUT_SIZE))
                }
                if (prefix == "video/" && format.containsKey(MediaFormat.KEY_ROTATION)) {
                    muxer.setOrientationHint(format.getInteger(MediaFormat.KEY_ROTATION))
                }
                if (format.containsKey(MediaFormat.KEY_DURATION)) durationUs = maxOf(durationUs, format.getLong(MediaFormat.KEY_DURATION))
                if (format.containsKey(MediaFormat.KEY_IS_ADTS)) format.setInteger(MediaFormat.KEY_IS_ADTS, 0)     // 头会去掉，见 adtsFrames
                sources += Source(ex, muxer.addTrack(format), prefix == "video/", format.getString(MediaFormat.KEY_MIME) == MediaFormat.MIMETYPE_AUDIO_AAC,
                    inputs.size > 1 && isAdts(file), isMpegTs(file), joints)
                if (shared) byTrack[idx] = sources.last()
            }
            val one = if (shared) extractors.single() else null
            // TS 里不要的轨道（只提取声音时的画面）也选上、读到就丢：不选的话系统照样把它攒在内存里
            if (one != null && isMpegTs(inputs[0].first)) for (i in 0 until one.trackCount) if (i !in byTrack) one.selectTrack(i)
            // TS 的时间戳通常不从 0 开始（如 1.4 秒）：整体平移到 0，各轨道相对位置不变，音画保持同步
            val base = sources.filter { !it.timeless }.mapNotNull { it.extractor.sampleTime.takeIf { t -> t >= 0 } }.minOrNull() ?: 0L
            for (s in sources) {
                if (!s.timeless) s.base = base                          // 不写时间的声音：和画面一起从 0 开始
                if (one == null) s.load()
            }
            if (inputs.size == 1 && one!!.sampleTrackIndex < 0) error("音轨没有内容")
            if (isCancelled()) throw CancellationException("已取消")
            muxer.start()
            val buffer = ByteBuffer.allocateDirect(maxOf(maxSize, 8 * 1024 * 1024))
            val info = MediaCodec.BufferInfo()
            var n = 0
            var written = 0L
            while (true) {
                if (++n % 64 == 0 && isCancelled()) throw CancellationException("已取消")
                val next = if (one == null) {
                    // 两个文件：按时间戳交错写入音视频，播放器读取更顺畅
                    sources.filter { !it.done }.minByOrNull { it.time } ?: break
                } else {
                    // 一个文件：读取器自己按时间先后给出两条轨道的样本
                    val i = one.sampleTrackIndex
                    if (i < 0) break
                    val mine = byTrack[i]
                    if (mine == null) {
                        readBytes += one.sampleSize.coerceAtLeast(0L)
                        one.advance()
                        continue
                    }
                    mine.load()
                    mine
                }
                val ex = next.extractor
                buffer.clear()
                val size = ex.readSampleData(buffer, 0)
                if (size < 0) {
                    if (one != null) break
                    next.done = true
                    continue
                }
                readBytes += size
                if (n % 64 == 0) {
                    onProgress(if (durationUs > 0) (next.time.toFloat() / durationUs).coerceIn(0f, 1f)
                               else (readBytes.toFloat() / totalBytes).coerceIn(0f, 1f))
                }
                val flags = if (ex.sampleFlags and MediaExtractor.SAMPLE_FLAG_SYNC != 0) MediaCodec.BUFFER_FLAG_KEY_FRAME else 0
                fun write(offset: Int, length: Int, at: Long, us: Long = 0) {
                    if (!next.fits(at)) return
                    info.set(offset, length, at.coerceAtLeast(0), flags)
                    muxer.writeSampleData(next.track, buffer, info)
                    next.wrote(at, us)
                    written++
                }
                val packed = if (next.ts && next.aac) adtsFrames(buffer, size) else null
                if (packed == null) write(0, size, next.time)
                else packed.first.forEachIndexed { k, (offset, length) -> write(offset, length, next.time + k * packed.second, packed.second) }
                ex.advance()
                if (one == null) next.load()
            }
            if (!extractors.all(::alive)) error("系统读取视频时中断了，没有读完")
            if (inputs.size == 1 && written == 0L) error("音轨没有内容")
            muxer.stop()
        } finally {
            extractors.forEach { it.release() }
            runCatching { muxer.release() }
        }
    }

    /**
     * 读取器背后的系统进程还在不在。它中途被系统结束（内存涨得太多等）时，读取器的接口都不报错：下一个样本是「没有」，
     * 和读到文件末尾一样。分得清的只有轨道数：读完了还是原来的几条，进程没了就变成 0。
     * 不查的话，读到一半的视频会被当成完整的存下来（两小时的只剩一小时），原来的文件也跟着删了。
     */
    private fun alive(ex: MediaExtractor) = runCatching { ex.trackCount }.getOrDefault(0) > 0
}
