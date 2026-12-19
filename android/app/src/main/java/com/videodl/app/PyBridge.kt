package com.videodl.app

import android.content.Context
import com.chaquo.python.Python
import org.json.JSONArray
import org.json.JSONObject

/** 解析要多等一会儿时（YouTube 拦了一下，自动再试），Python 叫一声：把这句话显示在卡片上。返回 false：卡片已经移除了，不用再试 */
fun interface ParseNote {
    fun show(text: String): Boolean
}

/** 调用 Python 端（android_bridge.py → 复用电脑版的解析核心）。 */
object PyBridge {
    private val bridge by lazy { Python.getInstance().getModule("android_bridge") }
    @Volatile var initialized = false
        private set
    private val module get() = if (initialized) bridge else error(AppInit.ERROR)

    fun init(ctx: Context) {
        if (initialized) return
        synchronized(this) {
            if (!initialized) {
                val module = bridge
                // SecureStore：登录信息（B站、网站 cookies）用 Android Keystore 里的密钥加密保存
                module.callAttr("init", ctx.filesDir.absolutePath, ctx.cacheDir.absolutePath, SecureStore)
                JsEngine.attach(ctx)
                MediaCaps.attach(ctx)
                module.callAttr("set_media_caps", MediaCaps)    // 这台手机能合并 / 播放哪些编码（YouTube 2K、4K）
                module.callAttr("set_js_engine", JsEngine)      // YouTube 的 JS 验证交给系统 V8
                module.callAttr("set_page_fetcher", PageFetcher(ctx.applicationContext))    // 抖音实况图
                initialized = true
            }
        }
    }

    /** 后台预先加载 yt-dlp（第一次解析就不用等了），返回用了几秒 */
    fun preload(): Double = module.callAttr("preload").toDouble()

    /** 要单独排队慢慢解析的链接（抖音：请求得太快会被要求人机验证） */
    fun needsQueue(url: String): Boolean = module.callAttr("needs_queue", url).toBoolean()

    /** probe=false：从选集加入的视频，不用再查一遍所属合集。 */
    fun parse(url: String, probe: Boolean, playlet: String, note: ParseNote): JSONObject =
        JSONObject(module.callAttr("parse", url, probe, note, playlet).toString())

    fun directMedia(key: String, choice: String): String = module.callAttr("direct_media_url", key, choice).toString()

    fun retain(key: String) = key.isNotEmpty() &&
        bridgeResult { module.callAttr("retain_result", key).toBoolean() }.getOrDefault(false)

    fun release(key: String) {
        if (key.isNotEmpty()) bridgeResult { module.callAttr("release_result", key) }
    }

    /** 归还解析调用本身持有的份额，包括界面关掉、去重后没显示的那些。 */
    fun releaseParsed(r: JSONObject) {
        release(r.optString("key"))
        r.optJSONObject("playlist")?.let { release(it.optString("key")) }
        r.optJSONArray("videos")?.let { a ->
            for (i in 0 until a.length()) release(a.getJSONObject(i).optString("key"))
        }
    }

    fun collectionEntries(key: String): JSONObject = JSONObject(module.callAttr("collection_entries", key).toString())

    /** B站 列表（UP 主主页 / 收藏夹…）的选集面板换来源：{entries, source} 或 {error} */
    fun collectionMore(key: String, source: String, cursor: String, urls: String): JSONObject =
        JSONObject(module.callAttr("collection_more", key, source, cursor, urls).toString())

    fun collectionSwitch(key: String, source: String): JSONObject =
        JSONObject(module.callAttr("collection_switch", key, source).toString())

    /** 我的 B站 收藏夹（要登录）：{playlist} 或 {error} */
    fun biliFavorites(): JSONObject = JSONObject(module.callAttr("bili_favorites").toString())

    /** 新手帮助（app/help_guide.py，和电脑版共用）：{qq, qq_text, tour, usage, faq}，每条是 [标题, 正文] */
    fun helpJson(): JSONObject = JSONObject(module.callAttr("help_json").toString())

    /** pick：图文帖只下这几张（「1,3,7」）；空 = 全部 */
    fun download(key: String, choice: String, outDir: String, cb: DownloadCallback, wantSubs: Boolean, pick: String = ""): JSONObject =
        JSONObject(module.callAttr("download", key, choice, outDir, cb, wantSubs, pick).toString())

    fun videoResumeToken(key: String, choice: String): String =
        module.callAttr("video_resume_token", key, choice).toString()

    fun videoResume(token: String, outDir: String, cb: DownloadCallback): JSONObject =
        JSONObject(module.callAttr("video_resume", token, outDir, cb).toString())

    /** 只下载其中一段的准备（见 android_bridge.clip_prepare、Clip.kt） */
    fun clipPrepare(key: String, choice: String, start: Double, end: Double, outDir: String, cb: DownloadCallback): JSONObject =
        JSONObject(module.callAttr("clip_prepare", key, choice, start, end, outDir, cb).toString())

    /** 网上文件的 [start, end) 这一块 */
    fun clipRead(id: Int, start: Long, end: Long): ByteArray =
        module.callAttr("clip_read", id, start, end).toJava(ByteArray::class.java)

    fun clipClose(id: Int) { module.callAttr("clip_close", id) }

    /** clipRead 出的错：{error, whole}；没出错返回 null */
    fun clipError(id: Int): JSONObject? = module.callAttr("clip_error", id).toString().ifEmpty { null }?.let { JSONObject(it) }

    /** 抓评论区并导出到 outRoot（见 android_bridge.comments_fetch） */
    fun commentsFetch(url: String, opts: String, outRoot: String, cb: CommentCallback, ytKey: String = ""): JSONObject =
        JSONObject(module.callAttr("comments_fetch", url, opts, outRoot, cb, ytKey).toString())

    /** 下载封面原图到 outDir：{path, ext} 或 {error} */
    fun cover(key: String, outDir: String, cb: DownloadCallback? = null): JSONObject =
        JSONObject(module.callAttr("cover", key, outDir, cb).toString())

    /** 弹幕版（start、end：只要其中一段的弹幕，时间从 0 开始；area：显示范围，画面高度的百分之几）：下载弹幕并排好位置：{xml, layout, count} 或 {error} */
    fun danmakuPrepare(key: String, choice: String, outDir: String, start: Double, end: Double, area: Int,
                       cb: DownloadCallback?): JSONObject =
        JSONObject(module.callAttr("danmaku_prepare", key, choice, outDir, start, end, area, cb).toString())

    // ---------------------------------------------------------- 下载历史
    fun historyAdd(key: String, choice: String, uri: String, size: Long, outputs: List<SavedOutput>, suffix: String = "") =
        module.callAttr("history_add", key, choice, uri, size, suffix, JSONArray(outputs.map { it.json() }).toString()).toLong()

    fun historyItem(id: Long) = module.callAttr("history_item", id).toString()
        .takeUnless { it.isEmpty() || it == "null" }?.let { JSONObject(it) }

    fun outputIdentity(path: String): String = module.callAttr("output_identity", path).toString()

    fun historyOutputs(rowId: Long): List<SavedOutput>? {
        val raw = module.callAttr("history_outputs", rowId).toString()
        if (raw == "null") return null
        val rows = JSONArray(raw)
        return List(rows.length()) { SavedOutput.from(rows.getJSONObject(it)) }
    }

    /** section：-1 = 全部，其它 = 某个分区 */
    fun historyList(search: String = "", section: Long = -1, limit: Int = 500): JSONArray =
        JSONArray(module.callAttr("history_list", search, section, limit).toString())
    fun historyDelete(id: Long) { module.callAttr("history_delete", id) }
    /** 详细信息：[[名称, 内容, 种类]]。media：从文件里读出来的；where：文件在哪（给人看的） */
    fun historyDetails(id: Long, media: String, where: String): JSONArray =
        JSONArray(module.callAttr("history_details", id, media, where).toString())
    fun historyClear() { module.callAttr("history_clear") }

    // ---------------------------------------------------------- 分区（和电脑版共用）
    fun sections(): JSONArray = JSONArray(module.callAttr("history_sections").toString())
    fun sectionCreate(name: String, icon: String, kind: String = "video"): Long =
        module.callAttr("section_create", name, icon, kind).toLong()

    // ---------------------------------------------------------- 解析记录（历史记录页、网盘分区）
    fun parseAdd(kind: String, pkey: String, title: String, platform: String, uploader: String, url: String, info: String,
                 count: Int, size: Long): Long =
        module.callAttr("parse_add", kind, pkey, title, platform, uploader, url, info, count, size).toLong()
    /** kind：空 = 全部，"video" / "pan"；section：-1 = 不限 */
    fun parseList(search: String = "", kind: String = "", section: Long = -1, limit: Int = 500): JSONArray =
        JSONArray(module.callAttr("parse_list", search, kind, section, limit).toString())
    fun parseCounts(): JSONObject = JSONObject(module.callAttr("parse_counts").toString())
    fun parseRename(id: Long, title: String) { module.callAttr("parse_rename", id, title) }
    fun parseMove(id: Long, sectionId: Long) { module.callAttr("parse_move", id, sectionId) }
    fun parseDelete(id: Long) { module.callAttr("parse_delete", id) }
    fun parseClear(kind: String = "") { module.callAttr("parse_clear", kind) }
    fun sectionUpdate(id: Long, name: String, icon: String) { module.callAttr("section_update", id, name, icon) }
    fun sectionDelete(id: Long) { module.callAttr("section_delete", id) }
    fun sectionHidden(id: Long, hidden: Boolean) { module.callAttr("section_hidden", id, hidden) }
    /** sectionId < 0 = 移出分区 */
    fun historyMove(id: Long, sectionId: Long) { module.callAttr("history_move", id, sectionId) }
    fun historyRename(id: Long, title: String) { module.callAttr("history_rename", id, title) }

    // ---------------------------------------------------------- 网站登录信息（导入的 cookies）
    fun cookiesPreview(text: String) = JSONObject(module.callAttr("cookies_preview", text).toString())
    fun cookiesAccept(text: String, chosen: String) = JSONObject(module.callAttr("cookies_accept", text, chosen).toString())
    fun cookiesImport(path: String): JSONObject = JSONObject(module.callAttr("cookies_import", path).toString())
    fun cookiesStatus(): JSONObject = JSONObject(module.callAttr("cookies_status").toString())
    fun cookiesClear(site: String = ""): JSONObject = JSONObject(module.callAttr("cookies_clear", site).toString())
    /** App 里网页登录后保存这个网站的 Cookie（cookiesJson：{域名: {名字: 值}}）。返回 cookiesStatus 或 {error} */
    fun saveSiteCookies(site: String, cookiesJson: String): JSONObject =
        JSONObject(module.callAttr("site_cookies_save", site, cookiesJson).toString())
    /** 每个保存过登录信息的网站，登录还有没有效（会联网问网站）：{文件名: {state, text}}。force：10 分钟内问过的也再问一次 */
    fun loginsCheck(force: Boolean): JSONObject = JSONObject(module.callAttr("logins_check", force).toString())
    /** 刚登录完 / 刚导入：登录成功没有（会联网）。{state: ok 有效 / bad 没登录上 / saved 没法确认, text, offline} */
    fun loginTest(site: String): JSONObject = JSONObject(module.callAttr("login_test", site).toString())

    // ---------------------------------------------------------- B站登录
    /** 保存 App 内网页登录得到的 cookies，返回账号状态 JSON 字符串。 */
    fun saveBiliCookies(cookieHeader: String): String = module.callAttr("save_bilibili_cookies", cookieHeader).toString()

    /** 扫码登录（长效）：生成二维码图片到 pngPath。 */
    fun qrStart(pngPath: String): JSONObject = JSONObject(module.callAttr("qr_start", pngPath).toString())
    fun qrPoll(): JSONObject = JSONObject(module.callAttr("qr_poll").toString())
    fun biliStatus(): JSONObject = JSONObject(module.callAttr("bili_status").toString())
    fun biliLogout(): JSONObject = JSONObject(module.callAttr("bili_logout").toString())

    // 解析内核在线更新 / 软件新版本（android_bridge.py 末尾）
    fun coreInfo(): JSONObject = JSONObject(module.callAttr("core_info").toString())
    /** channel：stable 稳定版 / nightly 预览版 */
    fun coreUpdate(channel: String, onProgress: (Float) -> Unit): JSONObject =
        JSONObject(module.callAttr("core_update", ProgressCallback(onProgress), channel).toString())
    /** 只查有没有新内核，不下载：{ok, latest, newer} */
    fun coreLatest(channel: String): JSONObject = JSONObject(module.callAttr("core_latest", channel).toString())
    fun coreReset(): JSONObject = JSONObject(module.callAttr("core_reset").toString())
    fun appCheck(current: String): JSONObject = JSONObject(module.callAttr("app_check", current).toString())
    /** 下载新版安装包到 dir 并核对：{path} 或 {error, cancelled, bad}。rel：appCheck 的原文；mirror=false：只从 GitHub 下 */
    fun appDownload(rel: String, dir: String, cb: DownloadCallback, mirror: Boolean): JSONObject =
        JSONObject(module.callAttr("app_download", rel, dir, cb, mirror).toString())

    fun setCodecPref(pref: String) { module.callAttr("set_codec_pref", pref) }
    fun setShowHdr(on: Boolean) { module.callAttr("set_show_hdr", on) }
    /** 直链多连接下载：每个文件同时用几条连接（1–32） */
    fun setConnections(n: Int) { module.callAttr("set_connections", n) }

    /** 迅雷链接、只有特征码的磁力先还原成普通链接 */
    fun unwrapLinks(text: String): String = module.callAttr("unwrap_links", text).toString()
    /** 没找到能解析的链接时的说明（电驴、FTP），没有要说的返回空的 */
    fun noLinkReason(text: String): String = module.callAttr("no_link_reason", text).toString()

    fun extractUrls(text: String): List<String> {
        val arr = JSONArray(module.callAttr("extract_urls", text).toString())
        return List(arr.length()) { arr.getString(it) }
    }
}

/** 内核更新的下载进度（0~1）。 */
@Suppress("FunctionName")
class ProgressCallback(private val onProgress: (Float) -> Unit) {
    fun on_progress(p: Double) = onProgress(p.toFloat())
}

/** Python 下载时回调：汇报进度、询问是否取消（方法名要和 Python 端一致）。 */
@Suppress("FunctionName")
class DownloadCallback(private val onProgress: (Long, Long, Long, String) -> Unit) {
    @Volatile var cancelled = false
    /** 加在阶段说明前面（「先下整个视频 · 视频 1/2」） */
    @Volatile var prefix = ""

    fun on_progress(done: Long, total: Long, speed: Long, stage: String) =
        onProgress(done, total, speed, listOf(prefix, stage).filter { it.isNotEmpty() }.joinToString(" · "))

    /** 只下载一段时：连不上、正在重试（「连接断开，正在重试（2/10）」），显示在哪由 Clip 定 */
    @Volatile var onRetry: ((String) -> Unit)? = null
    fun on_retry(text: String) { onRetry?.invoke(text) }

    fun is_cancelled(): Boolean = cancelled
}
