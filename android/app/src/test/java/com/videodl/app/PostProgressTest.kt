package com.videodl.app

import org.junit.Assert.assertEquals
import org.junit.Test

/** 合并、转换时的进度和「还要多久」（2.9.2） */
class PostProgressTest {
    @Test fun durationFromProbe() {
        assertEquals(8.02, Ffmpeg.duration("  Duration: 00:00:08.02, start: 1.458667, bitrate: 624 kb/s"), 0.001)
        assertEquals(2 * 3600 + 4 * 60 + 44.7, Ffmpeg.duration("Input #0\n  Duration: 02:04:44.70, start: 0.0"), 0.001)
        assertEquals(0.0, Ffmpeg.duration("  Duration: N/A, start: 1.4, bitrate: N/A"), 0.0)
    }

    /** 进度文件是 FFmpeg 9.0.3 的原样：每半秒添一段，只看最后一段 */
    @Test fun fractionFromProgressFile() {
        val steps = "bitrate=4521.3kbits/s\ntotal_size=1000\nout_time_us=2000000\nout_time_ms=2000000\nout_time=00:00:02.000000\nspeed=80x\nprogress=continue\n" +
            "bitrate=4521.3kbits/s\ntotal_size=5000\nout_time_us=6000000\nout_time_ms=6000000\nout_time=00:00:06.000000\nspeed=80x\nprogress=continue\n"
        assertEquals(0.6f, Ffmpeg.fraction(steps, 10.0, 0), 0.001f)             // 知道片子多长：按时间
        assertEquals(0.5f, Ffmpeg.fraction(steps, 0.0, 10000), 0.001f)          // 不知道：按大小
        assertEquals(0.6f, Ffmpeg.fraction(steps, 10.0, 10000), 0.001f)         // 都知道：时间优先（只取声音时大小对不上）
        assertEquals(1f, Ffmpeg.fraction(steps, 3.0, 0), 0f)                    // 时长估小了：不超过 100%
        assertEquals(0f, Ffmpeg.fraction(steps, 0.0, 0), 0f)
        assertEquals(0f, Ffmpeg.fraction("", 10.0, 10000), 0f)                  // 还没写第一段
        assertEquals(0f, Ffmpeg.fraction("total_size=N/A\nout_time_us=N/A\n", 10.0, 10000), 0f)
        assertEquals(0.3f, Ffmpeg.fraction("me_us=9\ntotal_size=1\nout_time_us=3000000\npro", 10.0, 0), 0.001f)    // 从半截读起
    }

    @Test fun etaFollowsTheClock() {
        var clock = 0L
        val m = EtaMeter { clock }
        assertEquals(-1, m.update(0f))
        clock = 3_000; assertEquals(-1, m.update(0.05f))        // 等了 3 秒才开始干：从这里起算，前面的不算
        clock = 3_200; assertEquals(-1, m.update(0.07f))        // 头半秒不估
        clock = 4_000; assertEquals(9, m.update(0.15f))         // 1 秒干了 10%：剩下 85% 还要 8.5 秒
        clock = 8_000; assertEquals(5, m.update(0.55f))
        clock = 11_000; assertEquals(2, m.update(0.85f))        // 每秒 10%，没变
        clock = 12_000; assertEquals(1, m.update(0.85f))        // 进度没动（挪索引那一步）：接着倒数
        clock = 20_000; assertEquals(1, m.update(0.85f))        // 估少了也不写 0、不写负数
        assertEquals(0.85f, m.fraction, 0f)
        assertEquals(1, m.update(0.5f))                         // 往回报的不理
        assertEquals(0.85f, m.fraction, 0f)
    }

    @Test fun etaWaitsForTheFirstPercent() {
        var clock = 0L
        val m = EtaMeter { clock }
        assertEquals(-1, m.update(0.001f))
        clock = 5_000; assertEquals(-1, m.update(0.004f))       // 才多了不到 1%：一除就是几十分钟，先不写
        clock = 6_000; assertEquals(310, m.update(0.02f))       // 6 秒干了 1.9%：剩下 98% 还要 309.5 秒，往上取整
    }

    @Test fun words() {
        assertEquals("", postText(0f, -1))
        assertEquals(" 43%", postText(0.43f, -1))
        assertEquals(" 43% · 还要约 12 秒", postText(0.431f, 12))
        assertEquals(" 99% · 还要约 1 秒", postText(1f, 1))                    // 没做完不写 100%
        assertEquals("59 秒", fmtLeft(59))
        assertEquals("1 分", fmtLeft(60))
        assertEquals("3 分 5 秒", fmtLeft(185))
        assertEquals("1 小时 2 分", fmtLeft(3725))
        assertEquals("2 小时", fmtLeft(7200))
        assertEquals("1 秒", fmtLeft(0))
    }
}
