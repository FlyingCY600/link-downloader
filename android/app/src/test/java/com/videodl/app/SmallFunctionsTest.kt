package com.videodl.app

import org.junit.Assert.assertEquals
import org.junit.Test

/*
 * 不靠手机系统的小函数，在电脑上就能测：gradlew :app:testDebugUnitTest（tools/release_check.py 里也有）。
 * 在这里安卓自己的接口都是空壳，调了什么也不做、返回 null / 0（build.gradle.kts 的 isReturnDefaultValues），
 * 所以存文件、界面、网络变化这些测不了，要在模拟器或手机上看。
 */

/** 一张表逐行比：错了会说是哪一行 */
private fun <A, B> table(vararg rows: Pair<A, B>, what: (A) -> B) = rows.forEach { (input, want) -> assertEquals("$input", want, what(input)) }

class StorageTest {
    @Test
    fun fileNames() = table(
        "普通的标题" to "普通的标题",
        "第1集|上:什么?" to "第1集｜上：什么？",                  // 看着一样的全角符号，和电脑版一致
        "a/b\\c*d\"e<f>g\r\nh\ti" to "a b c d e f g h i",        // 文件名里不能有的
        "  两头  和中间的   空格 " to "两头 和中间的 空格",
        "..hidden.." to "hidden",                                // 点开头的是隐藏文件
        "" to "video", " . " to "video", "/*<>" to "video",
        "字".repeat(100) to "字".repeat(80),
        "字".repeat(78) + "😀" to "字".repeat(78) + "😀",         // 一个表情占两位：正好放得下
        "字".repeat(79) + "😀" to "字".repeat(79),                // 只放得下一半：整个不要，不留半个
    ) { Storage.safeName(it) }

    @Test
    fun shorterLimit() {
        assertEquals("一二三", Storage.safeName("一二三四五", 3))
        assertEquals("一二", Storage.safeName("一二😀四五", 3))
    }
}

/** 「仅音频」开着时默认选哪一个 */
class PickAudioTest {
    private fun opt(kind: String, tag: String) = QualityOpt("$kind $tag", tag, kind, 0, 0, 1)

    @Test
    fun picks() = table(
        // B站、YouTube：有单独的音轨。无损、杜比排在前面，默认要普通音轨里最好的那条（标着「音频」）
        listOf(opt("video", "1080P"), opt("video", "720P"), opt("audio", "FLAC"), opt("audio", "音频"), opt("audio", "AAC64k")) to 3,
        // 抖音这类只有合在一起的视频：列表里是「提取 M4A」
        listOf(opt("video", "1080p"), opt("audio", "音频")) to 1,
        // 只有别的音轨（没标「音频」的）：第一条
        listOf(opt("video", "1080p"), opt("audio", "Opus128k"), opt("audio", "AAC64k")) to 1,
        // 没有声音可选：不动
        listOf(opt("video", "1080p"), opt("video", "720p")) to 0,
        // X 的动图、图文帖（背景音乐也列在里面）：不动
        listOf(opt("image", "GIF"), opt("video", "MP4")) to 0,
        listOf(opt("gallery", "图文"), opt("audio", "音频")) to 0,
        emptyList<QualityOpt>() to 0,
    ) { pickAudio(it) }
}

class ClipTest {
    /** 写进文件名的：和电脑版 app/clip.py 的 label 一样（那边的测试用的也是这几个数） */
    @Test
    fun inFileNames() = table(0.0 to "0m00s", 83.0 to "1m23s", 125.7 to "2m05s", 3599.9 to "59m59s", 3600.0 to "1h00m00s",
        3723.0 to "1h02m03s", 36_000.0 to "10h00m00s") { Clip.label(it) }

    @Test
    fun onScreen() = table(0.0 to "0:00", 83.0 to "1:23", 125.7 to "2:05", 3599.9 to "59:59", 3600.0 to "1:00:00",
        3723.0 to "1:02:03") { Clip.clock(it) }
}

class SizeTest {
    @Test
    fun sizes() = table(-1L to "", 0L to "", 1L to "1 B", 1023L to "1023 B", 1024L to "1 KB", 1_048_575L to "1024 KB",
        1_048_576L to "1.0 MB", 5_452_595L to "5.2 MB", 1_073_741_824L to "1.00 GB", 5_000_000_000L to "4.66 GB") { fmtSize(it) }
}

class AppUpdateTest {
    /** a 比 b 新吗 */
    @Test
    fun newer() = table(
        ("2.9.0" to "2.8.1") to true, ("2.8.1" to "2.9.0") to false, ("2.9.0" to "2.9.0") to false,
        ("2.10.0" to "2.9.0") to true, ("2.9.0" to "2.10.0") to false,            // 按数字比，不是按字母比
        ("2.8.1" to "2.8") to true, ("2.8" to "2.8.1") to false, ("2.8.0" to "2.8") to false,
        ("3" to "2.9.9") to true, ("2.9.0" to "") to true,                        // 读不到现在的版本号：当作有新的
    ) { (a, b) -> AppUpdate.newer(a, b) }
}

class PanModelTest {
    /** 整条网址是不是网盘分享、磁力、种子：是的交给网盘引擎，不是的去解析视频 */
    @Test
    fun panUrls() = table(
        "https://pan.baidu.com/s/1abcDEF" to true, "https://pan.baidu.com/s/1abc?pwd=abcd" to true, "http://yun.baidu.com/s/1abc" to true,
        "https://pan.baidu.com/share/init?surl=abc" to true, "https://pan.baidu.com/p/s/1abc" to true, "https://pan.baidu.com/wap/init?surl=a" to true,
        "https://pan.quark.cn/s/abc123" to true, "HTTPS://PAN.QUARK.CN/S/ABC" to true,
        "https://www.123pan.com/s/abc-def" to true, "https://123pan.cn/s/a" to true, "https://123684.com/s/abc-def" to true,
        "https://www.123865.com/s/a" to true, "https://www.123912.com/s/a" to true, "https://123592.com/s/a" to true,
        "https://1812345678.share.123pan.cn/123pan/abc" to true,
        "https://mega.nz/file/abc#key" to true, "https://mega.co.nz/#!abc" to true, "https://mega.io/file/abc" to true,
        "https://mypikpak.com/s/VNabc" to true, "https://www.mypikpak.net/s/VNabc" to true,
        "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567" to true,
        "https://example.com/a/b.torrent" to true, "https://example.com/b.torrent?x=1" to true,
        // 网盘自己的别的页面、别的网站
        "https://pan.baidu.com/disk/main" to false, "https://pan.quark.cn/list" to false, "https://www.123pan.com/Downloads" to false,
        "https://www.bilibili.com/video/BV1xx411c7mD" to false, "https://www.youtube.com/watch?v=abc" to false,
        "https://example.com/b.torrent.html" to false, "https://example.com/?f=b.torrent" to false,
        "https://example.com/?to=https://pan.quark.cn/s/abc" to false,            // 网盘链接只是别的网址里的一截
        "pan.quark.cn/s/abc" to false, "看看这个 https://pan.quark.cn/s/abc" to false, "" to false,
    ) { PanModel.isPanUrl(it) }

    /** 一段文字里像不像有网盘的链接：没写 https 的也算。宽一点没关系，到底有没有、是哪几个由引擎再认一遍（所以只写了个文件名的「种子.torrent」也算） */
    @Test
    fun panText() = table(
        "看看这个 https://pan.quark.cn/s/abc 提取码 abcd" to true, "pan.baidu.com/s/1abc" to true, "yun.baidu.com/s/1abc" to true,
        "123pan.com/s/a" to true, "123pan.cn/s/a" to true, "123684.com/s/a" to true, "123865.com/s/a" to true, "123912.com/s/a" to true,
        "123592.com/s/a" to true, "mega.nz/file/a" to true, "mega.co.nz/#!a" to true, "mega.io/file/a" to true,
        "mypikpak.com/s/a" to true, "mypikpak.net/s/a" to true, "种子在这 magnet:?xt=urn:btih:abc" to true, "种子.torrent" to true,
        "https://www.bilibili.com/video/BV1xx411c7mD" to false, "今天吃什么" to false, "" to false,
    ) { PanModel.hasPanLink(it) }
}

class NetGuardTest {
    /** 流量保护拦不拦：设置「用移动数据时」，在不在用流量，这段时间里选过「继续用流量下载」没有 */
    private val cases = arrayOf(
        Triple("ask", false, false) to false, Triple("ask", false, true) to false,
        Triple("ask", true, false) to true, Triple("ask", true, true) to false,
        Triple("continue", false, false) to false, Triple("continue", false, true) to false,
        Triple("continue", true, false) to false, Triple("continue", true, true) to false,
        Triple("wifi", false, false) to false, Triple("wifi", false, true) to false,
        Triple("wifi", true, false) to true, Triple("wifi", true, true) to true,          // 只用 Wi-Fi：选过「继续」也照样拦新加的
        Triple("没见过的值", true, false) to true,                                          // 设置坏了：先问，不偷跑流量
    )

    @Test
    fun rule() = table(*cases) { (mode, metered, allowed) -> NetGuard.blocks(mode, metered, allowed) }

    /** 软件里问的是 blocked，它自己去读那三个状态。后两个都是「是 / 否」，传反了编译器不会说，所以真的设好了再问一遍 */
    @Test
    fun blocked() = table(*cases) { (mode, metered, allowed) ->
        set("setMode", mode)
        set("setMetered", metered)
        set("setAllowMetered", allowed)
        NetGuard.blocked
    }

    /** 这三个状态外面改不了（private set），测试里绕过去 */
    private fun set(how: String, value: Any) =
        NetGuard::class.java.declaredMethods.first { it.name == how }.apply { isAccessible = true }.invoke(NetGuard, value)
}

class PickByResTest {
    private fun opts(vararg o: Pair<String, Int>) = o.map { (kind, res) -> QualityOpt("", "", kind, 0, res, 1) }

    @Test
    fun previewIsNotAnAutomaticAlternative() {
        val options = qualityOptions(org.json.JSONObject("""{"options":[
            {"label":"原画","tag":"原画","kind":"video","choice":"Source"},
            {"label":"540p","tag":"540p","kind":"video","choice":"540","res":540},
            {"label":"预览","tag":"预览","kind":"video","choice":"preview","preview":true}
        ]}"""))
        table(0 to 0, 720 to 1, 540 to 1, 360 to 1) { pickByRes(options, it) }
        assertEquals(0, pickByRes(listOf(options[0], options[2]), 720))
        assertEquals(0, pickByRes(listOf(options[2]), 720))
    }

    /** 批量下载「统一选 1080P」时，每个视频选列表里的第几个：不超过它的里面最高的 */
    @Test
    fun picks() {
        val full = opts("video" to 2160, "video" to 1080, "video" to 720, "video" to 360, "audio" to 0)
        table(0 to 0, -1 to 0, 2160 to 0, 4320 to 0, 1440 to 1, 1080 to 1, 1079 to 2, 720 to 2, 480 to 3,
            240 to 3) { pickByRes(full, it) }                                              // 240：都比它高，选最低的视频，不选音频
    }

    @Test
    fun oddLists() {
        assertEquals("什么都没有", 0, pickByRes(emptyList(), 1080))
        assertEquals("只有音频", 0, pickByRes(opts("audio" to 0), 1080))
        assertEquals("动图、图文：默认的存法", 0, pickByRes(opts("image" to 0, "video" to 720), 720))
        assertEquals("网站没说多高的，不当成合适的", 1, pickByRes(opts("video" to 0, "video" to 720), 1080))
    }
}
