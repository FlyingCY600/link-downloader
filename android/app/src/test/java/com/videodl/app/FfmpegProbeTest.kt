package com.videodl.app

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

/** 从 FFmpeg 打印的轨道信息里认编码。下面几段是手机上随包的 FFmpeg 9.0.3 的原话 */
class FfmpegProbeTest {
    private val hevcTs = """
        Input #0, mpegts, from 'h265.ts':
          Duration: 00:00:08.02, start: 1.458667, bitrate: 624 kb/s
          Program 1
            Metadata:
              service_name    : Service01
          Stream #0:0[0x100]: Video: hevc (HEVC / 0x43564548), yuv420p(tv), 640x360 [SAR 1:1 DAR 16:9], 25 fps, 25 tbr, 90k tbn, start 1.480000
          Stream #0:1[0x101]: Audio: aac ([15][0][0][0] / 0x000F), 48000 Hz, mono, fltp, 71 kb/s, start 1.458667
        At least one output file must be specified
    """.trimIndent()
    private val vp9 = """
        Input #0, matroska,webm, from 'v9.webm':
          Stream #0:0: Video: vp9, yuv420p(tv, progressive), 640x360, SAR 1:1 DAR 16:9, 25 fps, 25 tbr, 1k tbn
    """.trimIndent()
    private val m4a = """
        Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'a.m4a':
          Stream #0:0[0x1](und): Audio: aac (mp4a / 0x6134706D), 48000 Hz, mono, fltp, 127 kb/s (default)
    """.trimIndent()
    private val mp3Ts = """
        Input #0, mpegts, from 'mp3only.ts':
          Stream #0:0[0x100]: Audio: mp3 ([3][0][0][0] / 0x0003), 44100 Hz, mono, s16p, 64 kb/s, start 1.400000
    """.trimIndent()
    private val audioFirst = """
        Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'x.mp4':
          Stream #0:0[0x1](und): Audio: aac (mp4a / 0x6134706D), 44100 Hz, stereo, fltp, 127 kb/s (default)
          Stream #0:1[0x2](und): Video: h264 (avc1 / 0x31637661), yuv420p(progressive), 1280x720, 30 fps (default)
    """.trimIndent()

    @Test
    fun `video codec`() {
        assertEquals("hevc", Ffmpeg.videoCodec(hevcTs))
        assertEquals("vp9", Ffmpeg.videoCodec(vp9))
        assertEquals("h264", Ffmpeg.videoCodec(audioFirst))
        assertNull(Ffmpeg.videoCodec(m4a))
        assertNull(Ffmpeg.videoCodec(mp3Ts))
    }

    @Test
    fun `audio codec`() {
        assertEquals("aac", Ffmpeg.audioCodec(hevcTs))
        assertEquals("aac", Ffmpeg.audioCodec(m4a))
        assertEquals("aac", Ffmpeg.audioCodec(audioFirst))
        assertEquals("mp3", Ffmpeg.audioCodec(mp3Ts))
        assertNull(Ffmpeg.audioCodec(vp9))
    }

    /** 没装上 FFmpeg（单元测试里就是这样）时什么都不做，交回给系统的办法 */
    @Test
    fun `falls back when the program is missing`() {
        val f = java.io.File("nothing.ts")
        assertEquals(false, Ffmpeg.remux(f, java.io.File("out.mp4"), audioOnly = false, isCancelled = { false }))
        assertEquals(false, Ffmpeg.merge(f, f, java.io.File("out.mp4"), webm = false, isCancelled = { false }))
    }
}
