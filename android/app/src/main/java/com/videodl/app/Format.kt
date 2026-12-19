package com.videodl.app

import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/** 12345 → 1.2万 */
fun fmtCount(n: Int): String = if (n >= 10000) String.format(Locale.CHINA, "%.1f万", n / 10000.0).replace(".0万", "万") else n.toString()

fun fmtSize(n: Long): String = when {
    n <= 0 -> ""
    n < 1024 -> "$n B"
    n < 1024 * 1024 -> "%.0f KB".format(n / 1024.0)
    n < 1024L * 1024 * 1024 -> "%.1f MB".format(n / 1048576.0)
    else -> "%.2f GB".format(n / 1073741824.0)
}

internal fun fmtDuration(sec: Double): String {
    val s = sec.toInt(); if (s <= 0) return ""
    return if (s >= 3600) "%d:%02d:%02d".format(s / 3600, s / 60 % 60, s % 60) else "%02d:%02d".format(s / 60, s % 60)
}

/** 「还要约 12 秒」「还要约 3 分 5 秒」里的那段时间 */
internal fun fmtLeft(sec: Int): String = when {
    sec < 60 -> "${sec.coerceAtLeast(1)} 秒"
    sec < 3600 -> "${sec / 60} 分" + (if (sec % 60 != 0) " ${sec % 60} 秒" else "")
    else -> "${sec / 3600} 小时" + (if (sec / 60 % 60 != 0) " ${sec / 60 % 60} 分" else "")
}

/** 合并、转换时任务卡片上写的进度：「43% · 还要约 12 秒」。还不知道干到哪了是空的 */
internal fun postText(progress: Float, left: Int): String =
    if (progress <= 0f) "" else " ${(progress * 100).toInt().coerceAtMost(99)}%" + if (left > 0) " · 还要约 ${fmtLeft(left)}" else ""

/**
 * 合并、转换「还要多久」：从第一次报进度那一刻起，看这段时间干了百分之几，照这个速度估剩下的（这种活速度很稳，读写多快就多快）。
 * 不从任务一开始算：前面等合并位置、打开文件要一两秒，算进去的话开头会估大好几倍。
 * 进度没动的时候（FFmpeg 最后把索引挪到文件开头那一步不报进度）接着往下倒数，不停在原地。
 * 头半秒和头 1% 先不估：那时候一除，数字大得离谱。
 */
internal class EtaMeter(private val now: () -> Long = System::currentTimeMillis) {
    private var t0 = -1L                // 第一次报进度的时刻，和那时干到哪了
    private var f0 = 0f
    private var end = -1L               // 估出来几点干完
    var fraction = 0f
        private set

    /** 干到 [f]（0 到 1）了 → 还要几秒；还估不出来是 -1 */
    fun update(f: Float): Int {
        val t = now()
        if (f > fraction) {
            fraction = f.coerceAtMost(1f)
            if (t0 < 0) { t0 = t; f0 = fraction }
            else if (t - t0 >= 500 && fraction - f0 >= 0.01f) end = t + ((t - t0) * (1 - fraction) / (fraction - f0)).toLong()
        }
        return if (end < 0) -1 else ((end - t + 999) / 1000).toInt().coerceAtLeast(1)
    }
}

internal fun fmtTime(ts: Double): String = SimpleDateFormat("MM-dd HH:mm", Locale.CHINA).format(Date((ts * 1000).toLong()))

internal fun fmtAgo(ts: Double): String {
    val d = System.currentTimeMillis() / 1000.0 - ts
    return when {
        d < 60 -> "刚刚"
        d < 3600 -> "${(d / 60).toInt()} 分钟前"
        d < 86400 -> "${(d / 3600).toInt()} 小时前"
        d < 7 * 86400 -> "${(d / 86400).toInt()} 天前"
        else -> fmtTime(ts).substring(0, 5)
    }
}
