package com.videodl.app

import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import org.json.JSONObject

/** 解析内核（yt-dlp）：version 正在用的版本；downloaded 已下载的新版本（重启 App 后生效）；active 这次用的是在线更新的版本 */
data class CoreInfo(val version: String, val bundled: String, val downloaded: String, val active: Boolean,
                    val warning: String = "") {
    val label get() = "yt-dlp $version" + if (active) "（已在线更新）" else ""
    // 下载了新版本，或用户已要求下次启动时停用仍在运行的在线版。
    val pending get() = if (downloaded.isNotEmpty()) downloaded != version else active
}

/** save：图文的存法（图片 + 视频 / 动态照片 / 只要图片），别的选项是空的 */
data class QualityOpt(val label: String, val tag: String, val kind: String, val size: Long, val res: Int, val streams: Int,
                      val save: String = "", val choice: String = "", val direct: Boolean = false, val preview: Boolean = false) {
    /** 卡片上那一行窄，放不下全部：知道大小时不写码率（大小更要紧，展开的列表里都写着） */
    val short get() = if (size > 0) label.split(" · ").filterNot { it.endsWith("bps") }.joinToString(" · ") else label
}

/**
 * 「仅音频」开着时默认选哪一个：合并视频用的那条音轨（普通音轨里音质最好的，标着「音频」）> 列出来的第一条音频。
 * 没有单独音轨的视频，列表里是「提取 M4A」（先下视频再取出声音），也算。没有音频可选的（没声音的视频、动图、图文）不动。
 */
internal fun pickAudio(opts: List<QualityOpt>): Int {
    if (opts.firstOrNull()?.kind in listOf("image", "gallery")) return 0
    val audio = opts.withIndex().filter { it.value.kind == "audio" }
    return (audio.firstOrNull { it.value.tag == "音频" } ?: audio.firstOrNull())?.index ?: 0
}

/** 0 = 最高；否则选不超过该清晰度里最高的一个 */
internal fun pickByRes(opts: List<QualityOpt>, res: Int): Int {
    if (res <= 0 || opts.firstOrNull()?.kind == "image") return 0       // X 的动图：默认就是存成 GIF
    val videos = opts.withIndex().filter { it.value.kind == "video" && !it.value.preview }
    return videos.firstOrNull { it.value.res in 1..res }?.index ?: videos.lastOrNull()?.index ?: 0
}

data class HistoryHit(val quality: String, val uri: String, val ts: Double)
data class CollectionInfo(val kind: String, val title: String, val current: Int, val count: Int, val pos: String = "")
/** invalid：B站 收藏夹里已经失效（被删 / 下架）的视频，灰着显示、不能勾 */
/** group：B站 合集里有分P的那一集的标题（这一行是其中一个分P），no：第几集，p：第几P（见 app/collection.py） */
data class Episode(val index: Int, val url: String, val title: String, val duration: Double, val invalid: Boolean = false,
                   val group: String = "", val no: Int = 0, val p: Int = 0, val playlet: String = "")
/** B站 主页 / 我的收藏夹 的一个来源（投稿视频、某个收藏夹、合集…），选集面板顶上可以切换 */
data class EpisodeSource(val key: String, val label: String, val count: Int)
data class HistoryRecord(val id: Long, val title: String, val platform: String, val quality: String, val uri: String,
                         val size: Long, val ts: Double, val url: String, val exists: Boolean,
                         val sectionId: Long = -1, val origTitle: String = "")

/** 分区（和电脑版共用 app/history.py）：icon 是图标名，如 "star"、"brand_bilibili"。
 *  kind：video 视频分区（放下载好的视频）/ pan 网盘分区（放网盘分享的解析记录） */
data class Section(val id: Long, val name: String, val icon: String, val builtin: Boolean, val count: Int, val kind: String = "video",
                   val hidden: Boolean = false)

/** 正在新建（section = null）或编辑的分区；moveIn / moveParse：新建后把这条记录移进去 */
data class SectionEdit(val section: Section?, val moveIn: HistoryRecord?, val kind: String = "video", val moveParse: ParseRecord? = null)

/** 解析记录（历史记录页、网盘分区）：解析过的视频或网盘分享，点一下重新解析。kind：video / pan */
data class ParseRecord(val id: Long, val kind: String, val title: String, val origTitle: String, val platform: String,
                       val url: String, val info: String, val ts: Double, val sectionId: Long)

/** 图文帖里的一张图：第几张（从 1 起）、小图、有没有实况视频、原图 */
data class GalleryImage(val i: Int, val thumb: String, val live: Boolean, val url: String)

/** 解析结果里的一张卡片：视频、网盘分享、Telegram 对话 */
sealed interface ResultCard {
    /** 第几批加进来的：后加的排在上面（见 MainViewModel.cards） */
    val batch: Int
    /** 在列表里的编号，不能重复（重复会闪退） */
    val cardKey: String
}

class VideoItem(val id: Long, val url: String, override val batch: Int) : ResultCard {
    override val cardKey get() = "v$id"
    var state by mutableStateOf("parsing")        // parsing / ok / error
    var waiting by mutableStateOf(false)           // parsing 时：还在排队，没轮到
    var note by mutableStateOf("")                 // parsing 时：为什么要多等一会儿（YouTube 拦了一下，自动再试）
    var title by mutableStateOf(url)
    var platform by mutableStateOf("")
    var uploader by mutableStateOf("")
    var duration by mutableStateOf(0.0)
    var thumbnail by mutableStateOf("")
    var error by mutableStateOf("")
    var locked by mutableStateOf("")
    var options by mutableStateOf(listOf<QualityOpt>())
    var selected by mutableStateOf(0)
    var subs by mutableStateOf(listOf<String>())
    var history by mutableStateOf(listOf<HistoryHit>())
    var collection by mutableStateOf<CollectionInfo?>(null)
    var gallery by mutableStateOf("")              // 图文帖：「17 张图片」（空 = 视频）
    var images by mutableStateOf(listOf<GalleryImage>())    // 图文帖的每张图（小缩略图、选图片）
    var pick by mutableStateOf<Set<Int>?>(null)    // 图文帖：只下这几张（第几张）；null = 全部
    var danmaku by mutableStateOf(false)           // B站 视频有弹幕（可以生成弹幕版）
    var commentCount by mutableStateOf(0)          // B站显示的评论数（可以抓取评论区）
    var outdated by mutableStateOf(false)          // 解析失败，报错像是解析内核过期了
    var errorBody by mutableStateOf("")            // 解析失败：怎么办（error 是一句话说出了什么事）
    /** 解析失败时卡片上多给的按钮（app/explain.py）：login 去登录 / again 重新登录 / maybe 登录这个网站（不一定有用）/ import 怎么导入登录信息 */
    var act by mutableStateOf("")
    var loginSite = ""                             // 要登录哪个网站（主域名）
    var dead by mutableStateOf(false)              // 链接不对、加了密：重试也没用
    var help by mutableStateOf("")                 // 「看详细步骤」打开帮助里的哪一条（标题）
    var latestError = ""                           // 查到已经是最新内核时换上的报错（不再叫人去更新内核）
    val identity = Any()             // 卡片重解析后仍能找到自己的任务，不用让任务一直拿着卡片
    var key = ""                    // 这次解析
    var videoKey = ""               // 同一个视频，重新解析也不变
    var generation = 0
    var fromCollection = false
    var playlet = ""
    /** 列表卡片（state = "list"：B站 主页 / 收藏夹 / 播放列表）：选集面板的内容，点「选择视频」再打开 */
    var sheet: JSONObject? = null
    var listLabel by mutableStateOf("")     // 列表的类型：UP 主主页 / 收藏夹 / 合集…
    var listInfo by mutableStateOf("")      // 投稿视频 305 个 · 共 19 个列表
    var clip: Pair<Double, Double>? = null      // 上次「只下一段」填的时间（再打开时还在）
    var autoRes: Int? = null          // 从选集加入且勾了「自动下载」：解析完按这个清晰度下载（0 = 最高）

    /** 图文只选了几张时，清晰度那一行跟着写「所选 2 张图片」（原来是「全部 17 张图片」），实况也只数选中的。
     *  和电脑版 core.picked_label 一致，改这里要一起改 */
    fun pickedLabel(o: QualityOpt, text: String): String {
        val p = pick
        if (p == null || o.kind != "gallery") return text
        val lives = images.count { it.live && it.i in p }
        return text.replace(Regex("^全部 \\d+ 张图片"), "所选 ${p.size} 张图片")
            .replace(Regex(" \\+ \\d+ 段实况视频"), if (lives > 0) " + $lives 段实况视频" else "（都没有实况视频）")
            .replace(Regex(" · 其中 (\\d+) (张存成动态照片.*)")) { m ->
                if (lives > 0) " · 其中 ${minOf(lives, m.groupValues[1].toInt())} ${m.groupValues[2]}" else "（都没有实况视频）"
            }
    }
}

/** 选集窗口的内容。key / sources：B站 主页、收藏夹这类有好几个来源的列表（换来源时 episodes 跟着换） */
class EpisodeSheet(val kind: String, val title: String, val current: Int, episodes: List<Episode>,
                   val key: String = "", val sources: List<EpisodeSource> = emptyList(), source: String = "",
                   val episodeCount: Int = 0) {      // B站 合集一共几集（有分P展开时和 episodes 的个数不一样）
    var episodes by mutableStateOf(episodes)
    var source by mutableStateOf(source)
    var switching by mutableStateOf(false)
    internal var posts by mutableStateOf<org.json.JSONObject?>(null)
    internal var postRows = episodes
    internal var postMessage by mutableStateOf("")
    internal var reader by mutableStateOf<kotlinx.coroutines.Job?>(null)
    internal fun stopReading() {
        reader?.cancel()
        reader = null
    }
}

/** 导入的某个网站的登录信息：ageDays 导入了几天；expires 登录什么时候过期（秒，0 看不出来） */
data class CookieSite(val site: String, val name: String, val count: Int, val ageDays: Int, val expires: Long) {
    val expired get() = expires > 0 && expires * 1000 < System.currentTimeMillis()
}

/** 一个网站的登录还有没有效（问过网站了）。state：ok 有效 / bad 失效 / saved 没法确认 */
data class LoginState(val state: String, val text: String)

data class BiliAccount(val loggedIn: Boolean, val name: String = "", val vipLabel: String = "", val expired: Boolean = false)
