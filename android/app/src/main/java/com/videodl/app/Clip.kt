package com.videodl.app

import android.media.MediaCodec
import android.media.MediaDataSource
import android.media.MediaExtractor
import android.media.MediaFormat
import android.media.MediaMuxer
import android.os.Build
import org.json.JSONObject
import java.io.Closeable
import java.io.File
import java.io.IOException
import java.io.RandomAccessFile
import java.nio.ByteBuffer
import java.util.BitSet
import java.util.concurrent.CancellationException
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicLong

/**
 * 只下载视频里的一段（2-2）。手机上随包的 FFmpeg 只用来整段换封装，剪一段用系统的 MediaExtractor + MediaMuxer，不重新编码：
 * 画质不变、很快，但开头只能从关键帧开始，所以可能比选的时间早几秒。
 *
 * 不用把整个视频下完再剪：系统按时间找到那一段在文件里的位置，要哪一块才下哪一块（[RemoteFile]）；
 * HLS / DASH 由 Python 那边只下用得到的分片（app/clip.py）。这两种办法都不行时，才下完整个再剪。
 */
object Clip {
    /** 文件里的时间 = 整个视频里的时间 + [shift] 微秒（HLS 只下了后面几片时，文件从 0 开始） */
    private class Input(val kind: String, val shift: Long, val marker: () -> DolbyVision?, val open: () -> MediaExtractor)

    class Done(val start: Double, val end: Double, val note: String)

    /** 返回的内容和 PyBridge.download 一样（files 里只有剪好的那一个），多了 start / end：剪出来的实际是哪一段（秒） */
    fun download(task: DownloadTask, work: File, cb: DownloadCallback, stop: () -> Boolean): JSONObject {
        val (from, to) = task.section ?: error("没有选时间")
        val dir = File(work, "clip").apply { mkdirs() }
        cb.onRetry = { cb.on_progress(0, 0, 0, it) }
        val r = PyBridge.clipPrepare(task.parseKey, task.option.choice, from, to, dir.path, cb)
        if (!r.has("error")) {
            val remote = mutableListOf<RemoteFile>()
            try {
                val meter = Meter(cb)
                cb.onRetry = meter::retry
                val arr = r.getJSONArray("streams")
                val inputs = List(arr.length()) { i ->
                    val s = arr.getJSONObject(i)
                    if (s.has("id")) {
                        val size = s.getLong("size")
                        // 大小写在文件名里：暂停很久再继续时，网上的文件可能换过了，大小不一样就不能接着用
                        val f = RemoteFile(s.getInt("id"), size, File(dir, "s$i-$size.bin"), stop, meter::add)
                        remote += f
                        meter.have(f.cached)
                        Input(s.getString("kind"), 0, f::dolby) { MediaExtractor().apply { setDataSource(f.Source()) } }
                    } else local(s.getString("kind"), File(s.getString("path")), s.getDouble("offset"), stop)
                }
                val out = File(work, "clip.${r.getString("ext")}")
                val got = cut(inputs, out, from, to, stop, { length ->
                    // 这一段占整个视频的多少（网站没说多长时，用文件里写的）
                    val share = (to - from) / maxOf(task.duration, length, to - from)
                    remote.forEach { it.plan((it.size * share * 1.1).toLong()) }
                    meter.plan(remote.sumOf { (it.size * share).toLong() })
                }) { if (remote.isNotEmpty()) meter.at(it) }
                // 取消了、读网络出错了，系统都当成视频到头了：不能当作剪好了
                if (stop()) throw CancellationException("已取消")
                remote.firstNotNullOfOrNull { it.error }?.let { throw it }
                return result(r, out, got, from, r.optString("note"))
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                if (stop()) throw CancellationException("已取消")
                val net = remote.firstOrNull { it.error != null }
                android.util.Log.w("videodl", "只下载一段没成功", net?.error ?: e)
                // 断网了：报错，已经下的留着，点重试接着下。别的原因（系统看不懂网上这个文件…）才下完整个再剪
                net?.let { PyBridge.clipError(it.id) }?.let { if (!it.optBoolean("whole")) return it }
            } finally {
                remote.forEach { it.close() }
            }
        } else if (r.optBoolean("cancelled") || !r.optBoolean("whole")) {
            return r
        }
        return whole(task, work, from, to, cb, stop)
    }

    /** 老办法：整个下完再剪 */
    private fun whole(task: DownloadTask, work: File, from: Double, to: Double, cb: DownloadCallback, stop: () -> Boolean): JSONObject {
        cb.prefix = "先下整个视频"
        val r = PyBridge.download(task.parseKey, task.option.choice, work.absolutePath, cb, false)
        if (r.has("error")) return r
        val files = r.getJSONArray("files").let { a -> List(a.length()) { File(a.getString(it)) } }
        val ext = if (r.optBoolean("extractAudio")) "m4a" else r.optString("ext", "mp4").let { if (it in listOf("webm", "mp3", "m4a")) it else "mp4" }
        val kinds = if (files.size == 2) listOf("video", "audio")
                    else listOf(if (task.option.kind == "audio") "audio" else "both")
        val out = File(work, "clip.$ext")
        val got = try {
            cut(files.mapIndexed { i, f -> local(kinds[i], f, 0.0, stop) }, out, from, to, stop, {}) {}
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            throw IOException("这个视频没法只剪一段，请下载整个视频（${e.message ?: e.javaClass.simpleName}）", e)
        }
        r.put("tag", "${r.getString("tag")}] [片段 ${label(from)}-${label(to)}")
        return result(r, out, got, from, r.optString("note"))
    }

    private fun result(r: JSONObject, out: File, got: Done, from: Double, note: String): JSONObject {
        // 抖音这类视频关键帧隔得很远（八九秒一个）：早得多的时候说一声，免得以为剪错了
        val early = if (from - got.start < 2) "" else
            "从 ${clock(got.start)} 开始，比填的早 ${Math.round(from - got.start)} 秒：画面只能从关键帧开始剪"
        r.remove("extractAudio")  // 按音频轨剪过的片段已经只有声音。
        return r.put("files", org.json.JSONArray(listOf(out.path))).put("ext", out.extension)
            .put("start", got.start).put("end", got.end)
            .put("note", listOf(note, got.note, early).filter { it.isNotEmpty() }.joinToString("；"))
            .put("subs", org.json.JSONArray())
    }

    /** 83 → 1m23s（和电脑版 app/clip.py 的 label 一样） */
    fun label(sec: Double): String {
        val s = sec.toInt()
        return if (s >= 3600) "%dh%02dm%02ds".format(s / 3600, s / 60 % 60, s % 60) else "%dm%02ds".format(s / 60, s % 60)
    }

    /** 83 → 1:23，给用户看的 */
    fun clock(sec: Double): String {
        val s = sec.toInt()
        return if (s >= 3600) "%d:%02d:%02d".format(s / 3600, s / 60 % 60, s % 60) else "%d:%02d".format(s / 60, s % 60)
    }

    private fun local(kind: String, file: File, offset: Double, stop: () -> Boolean): Input {
        var f = file
        if (Muxer.isMpegTs(f)) {            // TS 里按时间定位不准：先换成 MP4（不重新编码）
            f = File(file.path + ".remux.mp4")
            Muxer.remux(file, f, audioOnly = kind == "audio", isCancelled = stop)
        }
        val first = MediaExtractor().run {
            try {
                setDataSource(f.path)
                for (i in 0 until trackCount) selectTrack(i)
                if (offset > 0) sampleTime else 0          // 整个文件的：文件里的时间就是视频的时间
            } finally {
                release()
            }
        }
        return Input(kind, first - (offset * 1e6).toLong(), { DolbyVision.find(f) }) { MediaExtractor().apply { setDataSource(f.path) } }
    }

    private class Track(val ex: MediaExtractor, val format: MediaFormat, val shift: Long, val video: Boolean) {
        /** 在剪出来的文件里是第几条轨道 */
        var index = 0
        var done = false
        /** 读完了。不能看时间是不是 -1：抖音这类的声音，最前面几帧的时间本来就是负数（编码器的预热数据） */
        val end get() = ex.sampleTrackIndex < 0
        /** 这一帧在整个视频里的时间（微秒） */
        val time get() = ex.sampleTime - shift
        val sync get() = ex.sampleFlags and MediaExtractor.SAMPLE_FLAG_SYNC != 0
    }

    private class Sample(val data: ByteBuffer, val time: Long, val flags: Int)

    /** 把 [from, to) 秒剪到 [out]。[ready]：定位好了、马上开始剪（参数是文件里写的总时长，秒，不知道是 0）；[onTime]：剪到哪了（0～1） */
    private fun cut(inputs: List<Input>, out: File, from: Double, to: Double, stop: () -> Boolean, ready: (Double) -> Unit,
                    onTime: (Float) -> Unit): Done {
        val a = (from * 1e6).toLong()
        val b = (to * 1e6).toLong()
        out.delete()
        val tracks = mutableListOf<Track>()
        var muxer: MediaMuxer? = null
        var dolby: ClipDolby? = null
        try {
            var length = 0L
            var maxSize = 8 * 1024 * 1024
            for (input in inputs) for (prefix in when (input.kind) { "both" -> listOf("video/", "audio/"); else -> listOf(input.kind + "/") }) {
                val ex = input.open()
                val idx = (0 until ex.trackCount).firstOrNull { ex.getTrackFormat(it).getString(MediaFormat.KEY_MIME)?.startsWith(prefix) == true }
                if (idx == null) {
                    ex.release()
                    if (input.kind == "both" && prefix == "audio/") continue            // 没有声音的视频
                    error("没有找到${if (prefix == "audio/") "声音" else "画面"}")
                }
                ex.selectTrack(idx)
                val format = ex.getTrackFormat(idx)
                if (format.containsKey(MediaFormat.KEY_DURATION)) length = maxOf(length, format.getLong(MediaFormat.KEY_DURATION))
                if (format.containsKey(MediaFormat.KEY_MAX_INPUT_SIZE)) maxSize = maxOf(maxSize, format.getInteger(MediaFormat.KEY_MAX_INPUT_SIZE))
                tracks += Track(ex, format, input.shift, prefix == "video/")
                val mime = format.getString(MediaFormat.KEY_MIME)
                if (mime == DolbyVision.MIME || mime == MediaFormat.MIMETYPE_VIDEO_HEVC) {
                    val marker = input.marker()
                    if (marker != null || mime == DolbyVision.MIME) {
                        dolby = clipDolby(marker, MediaCaps.hasDecoder(DolbyVision.MIME), Build.VERSION.SDK_INT)
                        if (dolby.hevc) format.setString(MediaFormat.KEY_MIME, MediaFormat.MIMETYPE_VIDEO_HEVC)
                    }
                }
            }
            val video = tracks.firstOrNull { it.video }
            // 有画面时从关键帧开始，声音跟着画面走；只有声音时从选的时间开始
            val start = if (video != null) seekVideo(video, a) else a
            for (t in tracks) if (!t.video) {
                t.ex.seekTo(start + t.shift, MediaExtractor.SEEK_TO_PREVIOUS_SYNC)
                while (!t.end && t.time < start) t.ex.advance()
            }
            // 这段时间里没有内容的轨道（声音比画面短）不要：留着空轨道，整个文件的时长会变得乱七八糟
            val (use, empty) = tracks.partition { !it.end && it.time < b }
            check(use.isNotEmpty()) { "这段时间里没有内容" }
            empty.forEach { it.ex.release() }
            tracks.retainAll(use)
            ready(length / 1e6)
            val raw = out.extension == "mp3"                // MP3 没有外壳：把每一帧原样接起来就是能放的文件
            val mux = if (raw) null else MediaMuxer(out.path, if (out.extension == "webm") MediaMuxer.OutputFormat.MUXER_OUTPUT_WEBM
                                                              else MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4)
            muxer = mux
            for (t in tracks) {
                if (t.video && t.format.containsKey(MediaFormat.KEY_ROTATION)) mux?.setOrientationHint(t.format.getInteger(MediaFormat.KEY_ROTATION))
                t.index = mux?.addTrack(t.format) ?: 0
            }
            mux?.start()
            val rawOut = if (raw) out.outputStream().buffered() else null
            val buffer = ByteBuffer.allocateDirect(maxSize)
            val info = MediaCodec.BufferInfo()
            fun write(t: Track, data: ByteBuffer, size: Int, time: Long, flags: Int) {
                if (rawOut != null) {
                    rawOut.write(ByteArray(size).also { data.position(0); data.get(it) })
                    return
                }
                info.set(0, size, time - start, flags)
                mux!!.writeSampleData(t.index, data, info)
            }
            // 画面按解码顺序存放，时间不是一直往后的（B 帧）：过了结尾的帧先攒着，后面又有结尾以前的帧时才一起写——它们要靠这些帧才解得出来
            val late = mutableListOf<Sample>()
            var n = 0
            var last = start
            while (true) {
                if (++n % 32 == 0) {
                    if (stop()) throw CancellationException("已取消")
                    onTime(((last - start).toFloat() / (b - start)).coerceIn(0f, 1f))
                }
                for (t in tracks) if (t.end) t.done = true
                val t = tracks.filter { !it.done }.minByOrNull { it.time } ?: break
                val time = t.time
                if ((!t.video && time >= b) || (t.video && time >= b && (t.sync || late.size >= MAX_REORDER))) {
                    t.done = true
                    continue
                }
                if (t.video && time < start) {              // 关键帧前面显示的帧：要靠更前面的画面才解得出来，不要
                    t.ex.advance()
                    continue
                }
                buffer.clear()
                val size = t.ex.readSampleData(buffer, 0)
                if (size < 0) { t.done = true; continue }
                val flags = if (t.sync) MediaCodec.BUFFER_FLAG_KEY_FRAME else 0
                if (t.video && time >= b) {
                    val copy = ByteBuffer.allocateDirect(size)
                    buffer.position(0).limit(size)
                    copy.put(buffer)
                    late += Sample(copy, time, flags)
                } else {
                    if (t.video) {
                        for (s in late) write(t, s.data, s.data.capacity(), s.time, s.flags)
                        late.clear()
                    }
                    write(t, buffer, size, time, flags)
                    last = maxOf(last, time)
                }
                t.ex.advance()
            }
            rawOut?.close()
            mux?.stop()
            mux?.release()
            muxer = null
            if (tracks.none { it.video }) dolby = null
            dolby?.finish(out)
            onTime(1f)
            return Done(start / 1e6, b / 1e6, dolby?.note.orEmpty())
        } catch (e: Throwable) {
            out.delete()
            throw e
        } finally {
            tracks.forEach { it.ex.release() }
            runCatching { muxer?.release() }
        }
    }

    /** 定位到不晚于 [at] 的最后一个关键帧，返回它的时间 */
    private fun seekVideo(t: Track, at: Long): Long {
        t.ex.seekTo(at + t.shift, MediaExtractor.SEEK_TO_PREVIOUS_SYNC)
        var best: Long? = null
        while (!t.end) {                    // 有的文件只能定位到大概的位置（分片 MP4 定位到片段开头）：往后找有没有更近的
            if (t.sync) {
                if (best == null || t.time <= at) best = t.time else break
            } else if (best != null && t.time > at + 1_000_000) break
            t.ex.advance()
        }
        checkNotNull(best) { "没有找到画面" }
        t.ex.seekTo(best + t.shift, MediaExtractor.SEEK_TO_PREVIOUS_SYNC)
        while (!t.end && !(t.sync && t.time == best)) t.ex.advance()
        check(!t.end) { "没有定位到画面" }
        return best
    }

    private const val MAX_REORDER = 16

    /** 下了多少、多快、还要下多少：一开始按时间占整个视频的比例估，剪起来以后按剪到哪了算。
     *  这一段比别处更费流量时，后算出来的总数会变大：进度停在原处等它追上，不往回退 */
    private class Meter(private val cb: DownloadCallback) {
        private val got = AtomicLong()
        private var old = 0L                    // 其中多少是上次（暂停、出错以前）就下好的
        private var guess = 0L
        private var frac = 0f
        private var mark = 0L
        private var markAt = System.nanoTime()
        private var speed = 0L
        private var part = 0f
        private var retry = ""
        @Volatile private var lastAt = System.nanoTime()

        /** 这一段大概要下多少。没有这个数之前（正在读文件开头的目录、找这一段的开头）只显示下了多少，百分比是 0 */
        @Synchronized fun plan(bytes: Long) {
            guess = got.get() + (bytes - old).coerceAtLeast(0)
        }

        @Synchronized fun have(bytes: Long) {
            old += bytes
            mark += bytes                       // 不算进速度里
            got.addAndGet(bytes)
        }

        fun add(n: Int) {
            got.addAndGet(n.toLong())
            lastAt = System.nanoTime()
            retry = ""
            report()
        }

        fun at(f: Float) {
            frac = f
            report()
        }

        /** 有一条连接在重试：别的连接还在收数据时不显示（一闪而过） */
        fun retry(text: String) {
            if (System.nanoTime() - lastAt < 2_000_000_000) return
            retry = text
            report()
        }

        @Synchronized private fun report() {
            val now = System.nanoTime()
            val d = got.get()
            val dt = (now - markAt) / 1e9
            if (dt >= 0.5) {
                speed = ((d - mark) / dt).toLong()
                mark = d
                markAt = now
            }
            if (guess == 0L) return cb.on_progress(d, 0, speed, retry.ifEmpty { "正在定位这一段" })
            val total = if (frac > 0.15f) d / frac else maxOf(guess, d + 1).toFloat()
            part = maxOf(part, minOf(d / total, 0.99f))
            cb.on_progress(d, if (part > 0f) (d / part).toLong() else total.toLong(), speed, retry)
        }
    }
}

/**
 * 网上的一个文件，要哪一块才下哪一块。下过的存在 [cache] 里（中间没下的地方是空洞，不占空间），暂停以后再继续时不用重下。
 * 真正的下载由 Python 那边做（代理、Cookie、备用地址、断了重试都和平常下载一样），几块同时下。
 */
class RemoteFile(val id: Int, val size: Long, cache: File, private val stop: () -> Boolean, private val onBytes: (Int) -> Unit) : Closeable {
    private val count = ((size + BLOCK - 1) / BLOCK).toInt()
    private val state = ByteArray(count)                        // 每一块：0 没有，1 正在下，2 有了
    private val map = File(cache.path + ".map")
    private val file: RandomAccessFile
    private val pool = Executors.newFixedThreadPool(THREADS)
    private val lock = Object()
    /** 上次（暂停、出错以前）下好的有多少 */
    val cached: Long
    private var asked = 0L                                     // 一共要了多少
    private var budget = -1L                                   // asked 到多少就不再提前多读；-1 = 还不知道

    /** 读网络出的错。系统的 MediaExtractor 读不到数据时会当成文件到头了，不会报错，所以用完要看一下这里 */
    @Volatile var error: Exception? = null
        private set

    init {
        if (cache.length() > 0 && map.exists()) {
            val have = BitSet.valueOf(map.readBytes())
            for (i in 0 until count) if (have[i]) state[i] = 2
        }
        cached = state.count { it == 2.toByte() } * BLOCK
        file = RandomAccessFile(cache, "rw")
    }

    /** 定位好了，接下来大概还要读这么多字节：快到这个数时不再提前多读，免得白下后面用不着的 */
    fun plan(bytes: Long) = synchronized(lock) { budget = asked + bytes }

    /** 给一个 MediaExtractor 用。每个 extractor 各拿一个：一直往后读时，提前多下一点（读得越久提前越多） */
    inner class Source : MediaDataSource() {
        /** 正在读的几个地方，各自连续读过的 [起点, 终点]，最近用的在最前。普通 MP4 的目录在文件开头，系统每读一帧都要回去翻一下目录
         *  再跳回来：要分开记，不然看着像到处乱跳，永远不会提前多下（只剩一条连接，慢的服务器上特别慢） */
        private val spots = ArrayDeque<LongArray>()

        private fun ahead(position: Long, n: Int): Long {
            val s = spots.firstOrNull { position in it[0] - BLOCK..it[1] + 4 * BLOCK } ?: longArrayOf(position, position)
            spots.remove(s)
            spots.addFirst(s)
            if (spots.size > 8) spots.removeLast()
            s[1] = maxOf(s[1], position + n)
            return s[1] - s[0]
        }

        override fun getSize(): Long = this@RemoteFile.size

        override fun readAt(position: Long, buffer: ByteArray, offset: Int, length: Int): Int {
            if (length == 0) return 0
            if (position !in 0 until this@RemoteFile.size) return -1
            val n = minOf(length.toLong(), this@RemoteFile.size - position).toInt()
            need(position, n, ahead(position, n))
            val b = ByteBuffer.wrap(buffer, offset, n)
            var at = position
            while (b.hasRemaining()) {
                val k = file.channel.read(b, at)
                if (k <= 0) throw IOException("缓存文件读不出来")
                at += k
            }
            return n
        }

        override fun close() {}
    }

    internal fun dolby(): DolbyVision? = Source().use { source ->
        DolbyVision.find(size) { at, buffer ->
            if (source.readAt(at, buffer, 0, buffer.size) != buffer.size) throw IOException("视频目录没有读完整")
        }
    }

    private fun need(at: Long, n: Int, ahead: Long) {
        val first = (at / BLOCK).toInt()
        val last = ((at + n - 1) / BLOCK).toInt()
        synchronized(lock) {
            // 还在读目录、定位时少提前一点：后面的画面多半用不着
            val most = if (budget < 0) INDEX_AHEAD else minOf(MAX_AHEAD, maxOf(BLOCK, budget - asked))
            val until = maxOf(last, minOf(count - 1, ((at + n + minOf(ahead, most) - 1) / BLOCK).toInt()))
            var i = first
            while (i <= until) {
                if (state[i] != 0.toByte()) { i++; continue }
                var j = i
                while (j < until && j - i + 1 < GROUP && state[j + 1] == 0.toByte()) j++
                for (k in i..j) state[k] = 1
                asked += (j - i + 1) * BLOCK
                val (p, q) = i to j
                pool.execute { fetch(p, q) }
                i = j + 1
            }
            while ((first..last).any { state[it] != 2.toByte() }) {
                error?.let { throw IOException(it.message, it) }
                if (stop()) throw IOException("已取消")
                lock.wait(200)
            }
        }
    }

    private fun fetch(i: Int, j: Int) {
        try {
            if (error != null || stop()) throw IOException("已取消")
            val at = i.toLong() * BLOCK
            val want = minOf(size, (j + 1L) * BLOCK) - at
            val data = PyBridge.clipRead(id, at, at + want)
            if (data.size.toLong() != want) throw IOException("数据没有收完整")
            val b = ByteBuffer.wrap(data)
            while (b.hasRemaining()) file.channel.write(b, at + b.position())
            synchronized(lock) {
                for (k in i..j) state[k] = 2
                lock.notifyAll()
            }
            onBytes(data.size)
        } catch (e: Exception) {
            synchronized(lock) {
                for (k in i..j) state[k] = 0
                if (!stop() && error == null) error = e
                lock.notifyAll()
            }
        }
    }

    override fun close() {
        runCatching { PyBridge.clipClose(id) }              // 正在重试的也马上停下
        pool.shutdownNow()
        pool.awaitTermination(3, java.util.concurrent.TimeUnit.SECONDS)
        synchronized(lock) {
            val have = BitSet(count)
            for (i in 0 until count) if (state[i] == 2.toByte()) have.set(i)
            runCatching { map.writeBytes(have.toByteArray()) }
            runCatching { file.close() }
        }
    }

    private companion object {
        const val BLOCK: Long = 256L * 1024
        const val GROUP: Int = 4                     // 一次请求最多要几块（1 MB）。不特意攒大块：单条连接慢的服务器上，大块要等很久，反而慢
        const val THREADS: Int = 6
        const val MAX_AHEAD: Long = 8L * 1024 * 1024
        const val INDEX_AHEAD: Long = 2L * 1024 * 1024
    }
}
