package com.videodl.app

import android.media.Image
import android.media.MediaCodec
import android.media.MediaCodecInfo
import android.media.MediaCodecList
import android.media.MediaExtractor
import android.media.MediaFormat
import java.io.File
import java.io.OutputStream
import java.util.concurrent.CancellationException
import kotlin.math.abs
import kotlin.math.max
import kotlin.math.min
import kotlin.math.pow
import kotlin.math.roundToInt
import kotlin.math.sqrt

/**
 * 把一小段没有声音的视频（X 的动图）转成 GIF：X 在上传时就把 GIF 转成了 MP4，原来的没有留下，只能转回来。
 * 手机上随包的 FFmpeg 只会换封装，不带解码和编码：用系统解码器取出每一帧、自己编码。怎么压到 1 MB 以内和电脑版（app/gif.py）一样：
 * 先减颜色（256 → 128，几乎看不出来），再降帧率（最低 10 帧），最后才缩小尺寸。
 *
 * 全片共用一个调色板；和上一帧一样（或几乎一样）的点写成透明、只写有变化的那一块，文件小很多。
 */
object GifMaker {
    private const val MAX_FPS = 25.0        // GIF 的帧间隔以 1/100 秒计，间隔太短时各家软件放出来的速度不一样
    private const val MIN_FPS = 10.0
    private const val MIN_SIDE = 100        // 短边最小缩到这么大
    private const val TRIES = 8
    private const val SAME = 3              // 每个颜色通道差这么多以内当作没变（视频压缩的噪点），不重写这个点

    /** note：压小以后画面明显变差时要告诉用户的话（没差多少就是空的；和电脑版 app/gif.py 的 note 一样） */
    class Result(val width: Int, val height: Int, val bytes: Long, val note: String)

    private fun note(w: Int, h: Int, fps: Double, gw: Int, gh: Int, gifFps: Double): String {
        val cuts = listOfNotNull("画面从 $w×$h 缩小到 $gw×$gh".takeIf { gw < w * 0.85 },
            "每秒 ${fps.roundToInt()} 帧减到 ${gifFps.roundToInt()} 帧".takeIf { gifFps < fps * 0.7 })
        return if (cuts.isEmpty()) "" else "为了压到 1 MB 以内，${cuts.joinToString("、")}。想要更清楚的：重新选「原尺寸」；" +
            "或者下载「MP4 视频」，交给 ChatGPT、Claude 这类 AI，让它转成 GIF 并压缩"
    }

    private class Plan(val colors: Int, val fps: Double, val scale: Double) {
        /** 现在是上限的 over 倍（大于 1）：下一次用什么 */
        fun shrink(over: Double): Plan {
            var left = over
            var f = fps
            if (colors > 128) left *= 0.78
            if (left > 1 && f > MIN_FPS) {
                val new = max(MIN_FPS, f / left)
                left *= (new / f).pow(0.8)  // 帧少了，前后两帧差得更多：省下来的比帧数少一点
                f = new
            }
            return Plan(128, f, if (left > 1) scale * 0.96 / sqrt(left) else scale)
        }
    }

    /** limit：压到多少字节以内，0 = 不压（原尺寸）。取消时抛 CancellationException */
    fun make(src: File, out: File, limit: Long, isCancelled: () -> Boolean = { false }): Result {
        // 第一遍：数清楚有几帧、每帧的时间，统计颜色
        val times = ArrayList<Long>()
        val hist = Histogram()
        var w = 0
        var h = 0
        decode(src, isCancelled) { argb, fw, fh, t -> w = fw; h = fh; times += t; hist.add(argb, fw * fh) }
        check(times.isNotEmpty()) { "动图里没有画面" }
        val gap = if (times.size > 1) (times.last() - times.first()) / (times.size - 1) else 100_000L
        val end = times.last() + max(gap, 20_000L)
        val srcFps = 1e6 / max(gap, 1L)
        val seconds = (end - times.first()) / 1e6

        var plan = Plan(256, min(srcFps, MAX_FPS), 1.0)
        if (limit > 0) {                    // 一看就会超很多的（一般每个像素 0.3 字节）直接从小的开始，少试几次
            val over = w.toDouble() * h * plan.fps * seconds * 0.3 / limit
            if (over > 4) plan = plan.shrink(over / 2)
        }
        for (n in 1..TRIES) {
            val scale = plan.scale.coerceAtLeast(MIN_SIDE.toDouble() / min(w, h)).coerceAtMost(1.0)
            val gw = max(1, (w * scale).roundToInt())
            val gh = max(1, (h * scale).roundToInt())
            val keep = pickFrames(times, if (plan.fps < srcFps * 0.98) plan.fps else 0.0)
            val smallest = plan.fps <= MIN_FPS && min(gw, gh) <= MIN_SIDE
            val last = limit <= 0 || n == TRIES || smallest
            val palette = hist.palette(plan.colors - 1)
            var i = 0
            var done = 0
            val size = out.outputStream().buffered(1 shl 16).use { stream ->
                val enc = Encoder(stream, gw, gh, palette, plan.colors)
                var small = IntArray(0)
                runCatching {
                    decode(src, isCancelled) { argb, fw, fh, _ ->
                        val at = i++
                        val k = keep.binarySearch(at)
                        if (k < 0) return@decode
                        if (gw != fw || gh != fh) {
                            if (small.isEmpty()) small = IntArray(gw * gh)
                            shrinkImage(argb, fw, fh, small, gw, gh)
                        }
                        // 这一帧显示到下一帧出现为止；时间从第一帧算起，舍入误差不会越积越多
                        val start = times[at] - times[0]
                        val next = (if (k + 1 < keep.size) times[keep[k + 1]] else end) - times[0]
                        enc.frame(if (gw != fw || gh != fh) small else argb, ((next + 5000) / 10_000 - (start + 5000) / 10_000).toInt())
                        done++
                        if (!last && enc.written > limit * 3 && done * 4 > keep.size) throw TooBig()      // 肯定超了：不用转完
                    }
                }.onFailure { if (it !is TooBig) throw it }
                enc.finish()
                enc.written
            }
            if (last || size <= limit) return Result(gw, gh, size,
                if (limit > 0) note(w, h, min(srcFps, MAX_FPS), gw, gh, plan.fps) else "")
            plan = plan.shrink(size.toDouble() * keep.size / max(done, 1) / limit)
        }
        error("转不成 GIF")
    }

    private class TooBig : RuntimeException()

    /** 降帧率时留下哪几帧（序号，从小到大）；fps = 0：全部 */
    private fun pickFrames(times: List<Long>, fps: Double): List<Int> {
        if (fps <= 0) return times.indices.toList()
        val step = 1e6 / fps
        val out = ArrayList<Int>()
        var slot = -1L
        for ((i, t) in times.withIndex()) {
            val s = ((t - times[0]) / step + 0.01).toLong()
            if (s != slot) { out += i; slot = s }
        }
        return out
    }

    // ---------------------------------------------------------------- 解码

    /** 按显示顺序给出每一帧：ARGB、宽、高、时间（微秒）。ARGB 数组是重复使用的 */
    private fun decode(src: File, isCancelled: () -> Boolean, onFrame: (IntArray, Int, Int, Long) -> Unit) {
        val ex = MediaExtractor()
        var codec: MediaCodec? = null
        try {
            ex.setDataSource(src.path)
            val track = (0 until ex.trackCount).firstOrNull {
                ex.getTrackFormat(it).getString(MediaFormat.KEY_MIME)?.startsWith("video/") == true
            } ?: error("没有找到视频画面")
            ex.selectTrack(track)
            val fmt = ex.getTrackFormat(track)
            val mime = fmt.getString(MediaFormat.KEY_MIME)!!
            fmt.setInteger(MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatYUV420Flexible)
            // 动图很小，用系统自带的软件解码器就够快，也最规矩（有的硬件解码器给出来的画面排列特殊，读不了）
            val software = MediaCodecList(MediaCodecList.REGULAR_CODECS).codecInfos.firstOrNull { c ->
                !c.isEncoder && c.isSoftwareOnly && c.supportedTypes.any { it.equals(mime, true) } &&
                    runCatching { c.getCapabilitiesForType(mime).isFormatSupported(fmt) }.getOrDefault(false)
            }
            val c = (if (software != null) MediaCodec.createByCodecName(software.name) else MediaCodec.createDecoderByType(mime))
                .also { codec = it }
            c.configure(fmt, null, null, 0)
            c.start()
            val info = MediaCodec.BufferInfo()
            var fed = false
            var argb = IntArray(0)
            while (true) {
                if (isCancelled()) throw CancellationException("已取消")
                if (!fed) {
                    val i = c.dequeueInputBuffer(5_000)
                    if (i >= 0) {
                        val n = ex.readSampleData(c.getInputBuffer(i)!!, 0)
                        if (n < 0) {
                            c.queueInputBuffer(i, 0, 0, 0, MediaCodec.BUFFER_FLAG_END_OF_STREAM)
                            fed = true
                        } else {
                            c.queueInputBuffer(i, 0, n, ex.sampleTime, 0)
                            ex.advance()
                        }
                    }
                }
                val o = c.dequeueOutputBuffer(info, 5_000)
                if (o < 0) continue
                if (info.size > 0) {
                    val img = c.getOutputImage(o) ?: error("这台手机的解码器不支持转 GIF")
                    val w = img.cropRect.width()
                    val h = img.cropRect.height()
                    if (argb.size != w * h) argb = IntArray(w * h)
                    toArgb(img, argb, c.outputFormat)
                    onFrame(argb, w, h, info.presentationTimeUs)
                }
                c.releaseOutputBuffer(o, false)
                if (info.flags and MediaCodec.BUFFER_FLAG_END_OF_STREAM != 0) break
            }
        } finally {
            codec?.let { runCatching { it.stop() }; it.release() }
            ex.release()
        }
    }

    /** YUV420 → ARGB。没写明标准的按 BT.601、有限范围算（小尺寸视频都是这样） */
    private fun toArgb(img: Image, out: IntArray, fmt: MediaFormat) {
        val hd = fmt.containsKey(MediaFormat.KEY_COLOR_STANDARD) &&
            fmt.getInteger(MediaFormat.KEY_COLOR_STANDARD) == MediaFormat.COLOR_STANDARD_BT709
        val full = fmt.containsKey(MediaFormat.KEY_COLOR_RANGE) &&
            fmt.getInteger(MediaFormat.KEY_COLOR_RANGE) == MediaFormat.COLOR_RANGE_FULL
        val yMul = if (full) 256 else 298
        val yOff = if (full) 0 else 16
        val rv = if (full) (if (hd) 403 else 359) else (if (hd) 459 else 409)
        val gu = if (full) (if (hd) 48 else 88) else (if (hd) 55 else 100)
        val gv = if (full) (if (hd) 120 else 183) else (if (hd) 136 else 208)
        val bu = if (full) (if (hd) 475 else 454) else (if (hd) 541 else 516)
        val crop = img.cropRect
        val w = crop.width()
        val h = crop.height()
        val rows = Array(3) { ByteArray(0) }
        var p = 0
        for (y in 0 until h) {
            for (k in 0..2) {
                if (k > 0 && y and 1 == 1) continue             // 色度每两行一份
                val plane = img.planes[k]
                val sub = if (k == 0) 0 else 1
                val buf = plane.buffer
                val start = ((crop.top + y) shr sub) * plane.rowStride + (crop.left shr sub) * plane.pixelStride
                val need = ((w + sub) shr sub) * plane.pixelStride - (plane.pixelStride - 1)
                if (rows[k].size < need) rows[k] = ByteArray(need)
                buf.position(start)
                buf.get(rows[k], 0, need)
            }
            val ys = rows[0]
            val us = rows[1]
            val vs = rows[2]
            val yStep = img.planes[0].pixelStride
            val uStep = img.planes[1].pixelStride
            val vStep = img.planes[2].pixelStride
            for (x in 0 until w) {
                val yy = yMul * ((ys[x * yStep].toInt() and 255) - yOff) + 128
                val u = (us[(x shr 1) * uStep].toInt() and 255) - 128
                val v = (vs[(x shr 1) * vStep].toInt() and 255) - 128
                out[p++] = (clamp((yy + rv * v) shr 8) shl 16) or (clamp((yy - gu * u - gv * v) shr 8) shl 8) or clamp((yy + bu * u) shr 8)
            }
        }
    }

    private fun clamp(v: Int) = if (v < 0) 0 else if (v > 255) 255 else v

    /** 缩小：每个点取原图里对应那一块的平均颜色 */
    private fun shrinkImage(src: IntArray, sw: Int, sh: Int, dst: IntArray, dw: Int, dh: Int) {
        for (y in 0 until dh) {
            val y0 = y * sh / dh
            val y1 = max(y0 + 1, ((y + 1) * sh + dh - 1) / dh)
            for (x in 0 until dw) {
                val x0 = x * sw / dw
                val x1 = max(x0 + 1, ((x + 1) * sw + dw - 1) / dw)
                var r = 0
                var g = 0
                var b = 0
                for (yy in y0 until y1) for (xx in x0 until x1) {
                    val c = src[yy * sw + xx]
                    r += c shr 16 and 255
                    g += c shr 8 and 255
                    b += c and 255
                }
                val n = (y1 - y0) * (x1 - x0)
                dst[y * dw + x] = ((r + n / 2) / n shl 16) or ((g + n / 2) / n shl 8) or ((b + n / 2) / n)
            }
        }
    }

    // ---------------------------------------------------------------- 调色板

    /** 颜色统计：每个通道 5 位，共 32768 格，每格记个数和颜色总和 */
    private class Histogram {
        private val count = LongArray(1 shl 15)
        private val sum = Array(3) { LongArray(1 shl 15) }

        fun add(argb: IntArray, n: Int) {
            for (i in 0 until n) {
                val c = argb[i]
                val k = (c shr 9 and 0x7C00) or (c shr 6 and 0x3E0) or (c shr 3 and 0x1F)
                count[k]++
                sum[0][k] += (c shr 16 and 255).toLong()
                sum[1][k] += (c shr 8 and 255).toLong()
                sum[2][k] += (c and 255).toLong()
            }
        }

        /** 选出最多 n 种颜色：先中位切分（每次把颜色差得最多的一堆切成两半），再用 k-means 微调几轮 */
        fun palette(n: Int): IntArray {
            val bins = count.indices.filter { count[it] > 0 }.toIntArray()
            val ch = Array(3) { k -> FloatArray(bins.size) { i -> sum[k][bins[i]].toFloat() / count[bins[i]] } }
            val weight = FloatArray(bins.size) { count[bins[it]].toFloat() }
            class Box(val items: IntArray) {
                var axis = 0
                var spread = 0.0

                init {
                    for (k in 0..2) {
                        var s = 0.0
                        var m = 0.0
                        for (i in items) { s += weight[i]; m += weight[i] * ch[k][i].toDouble() }
                        m /= s
                        var v = 0.0
                        for (i in items) { val d = ch[k][i] - m; v += weight[i] * d * d }
                        if (v > spread) { spread = v; axis = k }
                    }
                    if (items.size < 2) spread = 0.0
                }
            }

            val boxes = arrayListOf(Box(bins.indices.toList().toIntArray()))
            while (boxes.size < n) {
                val b = boxes.maxByOrNull { it.spread }!!
                if (b.spread <= 0.0) break
                val sorted = b.items.sortedBy { ch[b.axis][it] }
                val half = sorted.sumOf { weight[it].toDouble() } / 2
                var acc = 0.0
                var cut = 0
                while (cut < sorted.size - 1) { acc += weight[sorted[cut]]; cut++; if (acc >= half) break }
                boxes.remove(b)
                boxes += Box(sorted.subList(0, cut).toIntArray())
                boxes += Box(sorted.subList(cut, sorted.size).toIntArray())
            }
            val cs = Array(3) { k ->
                FloatArray(boxes.size) { j ->
                    var s = 0.0
                    var m = 0.0
                    for (i in boxes[j].items) { s += weight[i]; m += weight[i] * ch[k][i].toDouble() }
                    (m / s).toFloat()
                }
            }
            repeat(4) {
                val s = Array(4) { DoubleArray(boxes.size) }
                for (i in bins.indices) {
                    var best = 0
                    var bd = Float.MAX_VALUE
                    for (j in boxes.indices) {
                        val dr = cs[0][j] - ch[0][i]
                        val dg = cs[1][j] - ch[1][i]
                        val db = cs[2][j] - ch[2][i]
                        val d = 2 * dr * dr + 4 * dg * dg + 3 * db * db
                        if (d < bd) { bd = d; best = j }
                    }
                    for (k in 0..2) s[k][best] += weight[i] * ch[k][i].toDouble()
                    s[3][best] += weight[i].toDouble()
                }
                for (j in boxes.indices) if (s[3][j] > 0) for (k in 0..2) cs[k][j] = (s[k][j] / s[3][j]).toFloat()
            }
            return IntArray(boxes.size) { j ->
                (clamp(cs[0][j].roundToInt()) shl 16) or (clamp(cs[1][j].roundToInt()) shl 8) or clamp(cs[2][j].roundToInt())
            }
        }
    }

    // ---------------------------------------------------------------- GIF 文件

    /** colors：颜色表大小（256 / 128，2 的整数次方），最后一格留给「透明」 */
    private class Encoder(private val out: OutputStream, private val w: Int, private val h: Int, private val palette: IntArray,
                          private val colors: Int) {
        var written = 0L
            private set
        private val bits = 31 - Integer.numberOfLeadingZeros(colors)
        private val clear = colors - 1                      // 透明色的编号
        private val lut = ByteArray(1 shl 18)               // 每个通道 6 位 → 最接近的颜色（0 = 还没算过，所以存的是编号 + 1）
        private val shown = IntArray(w * h)                 // 每个点现在显示的是由什么颜色来的
        private val index = IntArray(w * h) { -1 }          // 每个点现在显示的颜色编号
        private val line = ByteArray(w * h)
        private var waiting: ByteArray? = null              // 上一帧编好了先不写：下一帧要是完全没变，就把它的时间加长
        private var waitingDelay = 0
        private var first = true

        init {
            write("GIF89a".toByteArray(Charsets.US_ASCII))
            short(w); short(h)
            byte(0x80 or ((bits - 1) shl 4) or (bits - 1)); byte(0); byte(0)
            for (i in 0 until colors) {
                val c = palette.getOrElse(i) { 0 }
                byte(c shr 16); byte(c shr 8); byte(c)
            }
            byte(0x21); byte(0xFF); byte(11)
            write("NETSCAPE2.0".toByteArray(Charsets.US_ASCII))
            byte(3); byte(1); short(0); byte(0)             // 一直循环
        }

        private fun write(b: ByteArray, n: Int = b.size) { out.write(b, 0, n); written += n }
        private fun byte(v: Int) { out.write(v); written++ }
        private fun short(v: Int) { byte(v); byte(v shr 8) }

        private fun nearest(r: Int, g: Int, b: Int): Int {
            val k = (r shr 2 shl 12) or (g shr 2 shl 6) or (b shr 2)
            val hit = lut[k].toInt() and 255
            if (hit != 0) return hit - 1
            val cr = r and 0xFC or 2
            val cg = g and 0xFC or 2
            val cb = b and 0xFC or 2
            var best = 0
            var bd = Int.MAX_VALUE
            for (i in palette.indices) {
                val dr = (palette[i] shr 16 and 255) - cr
                val dg = (palette[i] shr 8 and 255) - cg
                val db = (palette[i] and 255) - cb
                val d = 2 * dr * dr + 4 * dg * dg + 3 * db * db
                if (d < bd) { bd = d; best = i }
            }
            lut[k] = (best + 1).toByte()
            return best
        }

        fun frame(argb: IntArray, delay: Int) {
            var x0 = w
            var y0 = h
            var x1 = -1
            var y1 = -1
            for (y in 0 until h) for (x in 0 until w) {
                val p = y * w + x
                val c = argb[p]
                val old = shown[p]
                line[p] = clear.toByte()
                if (!first && abs((c shr 16 and 255) - (old shr 16 and 255)) <= SAME && abs((c shr 8 and 255) - (old shr 8 and 255)) <= SAME &&
                    abs((c and 255) - (old and 255)) <= SAME) continue
                val d = BAYER[(y and 7) * 8 + (x and 7)]    // 很轻的有序抖动（±3）：渐变不会一道一道的
                val i = nearest(clamp((c shr 16 and 255) + d), clamp((c shr 8 and 255) + d), clamp((c and 255) + d))
                shown[p] = c
                if (i == index[p]) continue
                index[p] = i
                line[p] = i.toByte()
                if (x < x0) x0 = x
                if (x > x1) x1 = x
                if (y < y0) y0 = y
                if (y > y1) y1 = y
            }
            if (x1 < 0) { waitingDelay += delay; return }   // 和上一帧一模一样
            flush()
            first = false
            waiting = image(x0, y0, x1 - x0 + 1, y1 - y0 + 1)
            waitingDelay = delay
        }

        private fun flush() {
            val data = waiting ?: return
            byte(0x21); byte(0xF9); byte(4)
            byte(1 shl 2 or 1)                              // 画完留着；有透明色
            short(max(waitingDelay, 2)); byte(clear); byte(0)
            write(data)
            waiting = null
        }

        fun finish() { flush(); byte(0x3B) }

        /** 一块图像：位置、大小 + LZW 压缩的数据 */
        private fun image(x0: Int, y0: Int, iw: Int, ih: Int): ByteArray {
            val o = java.io.ByteArrayOutputStream(iw * ih / 2 + 64)
            o.write(0x2C)
            for (v in intArrayOf(x0, y0, iw, ih)) { o.write(v); o.write(v shr 8) }
            o.write(0)
            o.write(bits)
            val block = ByteArray(255)
            var used = 0
            var acc = 0
            var accBits = 0
            var width = bits + 1
            val reset = 1 shl bits
            val end = reset + 1
            var next = end + 1
            java.util.Arrays.fill(keys, -1)
            fun code(c: Int) {
                acc = acc or (c shl accBits)
                accBits += width
                while (accBits >= 8) {
                    block[used++] = acc.toByte()
                    acc = acc ushr 8
                    accBits -= 8
                    if (used == 255) { o.write(255); o.write(block, 0, 255); used = 0 }
                }
            }
            code(reset)
            var prefix = -1
            for (y in y0 until y0 + ih) for (p in y * w + x0 until y * w + x0 + iw) {
                val c = line[p].toInt() and 255
                if (prefix < 0) { prefix = c; continue }
                val key = prefix shl 8 or c
                var s = (key * -1640531535) ushr 19         // 13 位的散列
                while (keys[s] != -1 && keys[s] != key) s = (s + 1) and 8191
                if (keys[s] == key) { prefix = codes[s]; continue }
                code(prefix)
                if (next < 4096) {
                    if (next == 1 shl width) width++
                    keys[s] = key
                    codes[s] = next++
                } else {                                    // 编码表满了：清空重来
                    code(reset)
                    java.util.Arrays.fill(keys, -1)
                    next = end + 1
                    width = bits + 1
                }
                prefix = c
            }
            code(prefix)
            if (next == 1 shl width && width < 12) width++
            code(end)
            if (accBits > 0) { block[used++] = acc.toByte() }
            if (used > 0) { o.write(used); o.write(block, 0, used) }
            o.write(0)
            return o.toByteArray()
        }

        private val keys = IntArray(8192)
        private val codes = IntArray(8192)
    }

    /** 8×8 有序抖动表，换算成 -3…+3 */
    private val BAYER = IntArray(64) { i ->
        val x = i and 7
        val y = i shr 3
        val q = x xor y
        val v = (y and 4 shr 2) or (q and 4 shr 1) or (y and 2 shl 1) or (q and 2 shl 2) or (y and 1 shl 4) or (q and 1 shl 5)
        ((v - 31.5) * 7 / 64).roundToInt()
    }
}
