package com.videodl.app

import android.app.Application
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.state.ToggleableState
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import androidx.lifecycle.viewModelScope
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.concurrent.atomic.AtomicLong

val PAN_PROVIDERS = linkedMapOf("baidu" to "百度网盘", "quark" to "夸克网盘", "pan123" to "123云盘", "mega" to "Mega",
    "pikpak" to "PikPak",            // 2.8.0：图片、音频、短视频不用登录，别的登录后先转存再下
    "torrent" to "BT 种子",          // 磁力链接 / 种子文件（2.7.0），也由网盘引擎下载
    "telegram" to "Telegram")       // Telegram 频道也由网盘引擎解析和下载（TgModel.kt）
val PAN_LOGIN_PROVIDERS = listOf("baidu", "quark", "pan123", "pikpak")
/** 在浏览器里授权登录的，别的都是扫码 */
val PAN_BROWSER_LOGIN = setOf("pikpak")
/** 下载前可能要先临时转存到自己网盘的（夸克；百度非会员的大文件；PikPak 不登录下不全的） */
val PAN_STAGE_PROVIDERS = listOf("baidu", "quark", "pikpak")
val PAN_LOGOS = mapOf("baidu" to "brand_baidupan", "quark" to "brand_quark", "pan123" to "brand_123pan", "mega" to "brand_mega",
    "pikpak" to "brand_pikpak", "torrent" to "magnet", "telegram" to "brand_telegram")

/** 网盘分享里的一个文件 / 文件夹（文件树的一行）。state：勾选状态，文件夹可能是「部分勾选」。 */
class PanNode(val entry: JSONObject, val depth: Int, val parent: PanNode?) {
    val id: String = entry.optString("id")
    val name: String = entry.optString("name")
    val lname = name.lowercase()            // 搜索用
    val isDir = entry.optBoolean("isDir")
    val size = entry.optLong("size", -1)
    var state by mutableStateOf(ToggleableState.On)
    /** 还没读出来的内容算不算勾选：最后一次整个勾上 / 取消这个文件夹时的状态（文件夹读到一半时用） */
    var restState = ToggleableState.On
    var expanded by mutableStateOf(false)
    var loading by mutableStateOf(false)
    /** 大文件夹读取中显示的进度，如「读取中 300/4236」 */
    var loadNote by mutableStateOf("")
    var loaded = false
    val children = mutableStateListOf<PanNode>()
    /** 名字一行放不下（被省略了）/ 点开显示了完整的名字 */
    var nameCut by mutableStateOf(false)
    var nameOpen by mutableStateOf(false)

    internal fun listingFailed() {
        if (children.isEmpty()) expanded = false
        else loadNote = "未读完，重新展开重试"
    }

    internal fun child(o: JSONObject) =
        PanNode(o, depth + 1, this).also { it.state = restState; it.restState = restState }

    /** 只在第一页仍然匹配时保留勾选和展开。重试时目录可能已变化，不能凭 ID 沿用旧文件。 */
    internal fun finishListing(entries: JSONArray): Boolean {
        val changed = children.indices.any { i ->
            val row = entries.optJSONObject(i)
            val old = children[i]
            row == null || old.id != row.optString("id") || old.name != row.optString("name") ||
                old.size != row.optLong("size", -1) || old.isDir != row.optBoolean("isDir") ||
                old.entry.optString("path") != row.optString("path") || old.entry.optLong("modTime") != row.optLong("modTime")
        }
        if (changed) {
            children.clear()
            state = ToggleableState.Off
            restState = ToggleableState.Off
        }
        loaded = true
        val start = children.size
        children.addAll(List(entries.length() - start) { child(entries.getJSONObject(start + it)) })
        return changed
    }
}

/** 搜索或收起上级目录会隐藏预览，但不能绕过下载前检查。 */
internal fun incompleteSelection(nodes: List<PanNode>): String? {
    for (n in nodes) {
        if (!n.isDir || n.state == ToggleableState.Off) continue
        if (n.loading && n.state == ToggleableState.Indeterminate) return "文件夹还在读取，读完再点下载"
        if (!n.loading && !n.loaded && n.children.isNotEmpty()) return "选中的文件夹未读完，请重新展开重试，或取消勾选该文件夹"
        incompleteSelection(n.children)?.let { return it }
    }
    return null
}

/** 首页里的一个网盘分享。state：opening 打开中 / password 要提取码 / error 出错 / list 文件列表 */
class PanShare(val seq: Long, val link: JSONObject, override val batch: Int) : ResultCard {
    override val cardKey get() = "p$seq"
    val provider: String = link.optString("provider")
    val linkId: String = link.optString("id")
    var state by mutableStateOf("opening")
    var error by mutableStateOf("")
    var pwd by mutableStateOf(link.optString("pwd"))
    var pwdLabel by mutableStateOf("提取码")
    var pwdWrong by mutableStateOf(false)
    var title by mutableStateOf(link.optString("url"))
    var note by mutableStateOf("")
    /** 「会先临时转存到你的网盘、还剩多少空间」的提醒；stageWarn：有文件放不下；stageLogin：登录以后就能下（旁边放登录按钮） */
    var stage by mutableStateOf("")
    var stageWarn by mutableStateOf(false)
    var stageLogin by mutableStateOf(false)
    // PikPak 的免登录文件仍能下载。
    val stageBlocked get() = stageLogin && (provider == "baidu" || provider == "quark")
    internal fun setStage(note: JSONObject?) {
        stage = note?.optString("text").orEmpty()
        stageWarn = note?.optBoolean("warn") == true
        stageLogin = note?.optBoolean("login") == true
    }
    var stageSeq = 0
    /** 登录以后加一：提醒要重新问 */
    var stageAgain by mutableStateOf(0)
    var session = ""
    val roots = mutableStateListOf<PanNode>()
    var adding by mutableStateOf(false)
    var repeatBatch by mutableStateOf("")
    var addNote by mutableStateOf("")
    val batchIds = mutableStateListOf<Long>()
    var req = 0L
    /** 搜索文件名（文件太多时）：搜索词；没点开过的文件夹第一次搜的时候一次读完（listTree） */
    var query by mutableStateOf("")
    var treeReq = 0L
    var treeLoading by mutableStateOf(false)
    var treeNote by mutableStateOf("")
    val treeAsked = HashSet<String>()
    val autoOpen = ArrayList<PanNode>()     // 搜索时自动展开的文件夹（清空搜索时收回去）
    val q get() = query.trim().lowercase()
    val name get() = PAN_PROVIDERS[provider] ?: link.optString("providerName", "网盘")
    val key get() = "$provider:$linkId"

    /** 分享链接（有提取码时带上 pwd=，以后重新解析不用再输入） */
    fun shareUrl(): String {
        val url = link.optString("url")
        return if (pwd.isNotEmpty() && provider != "mega" && "pwd=" !in url) url + (if ("?" in url) "&" else "?") + "pwd=$pwd" else url
    }
}

internal const val PAN_PAGE_SIZE = 50

internal fun panFilePage(tasks: List<PanTask>, page: Int): List<PanTask> {
    val start = page.coerceIn(0, tasks.lastIndex.coerceAtLeast(0) / PAN_PAGE_SIZE) * PAN_PAGE_SIZE
    return tasks.subList(start, minOf(start + PAN_PAGE_SIZE, tasks.size))
}

/** 一次「下载」= 一个批次（网盘引擎里的一批任务）。 */
class PanBatch(val id: Long, val provider: String, title: String, url: String, saveDir: String,
               taskIds: List<String>, val ts: Long, state: String) {
    var title by mutableStateOf(title)
        private set
    var url by mutableStateOf(url)
        private set
    var saveDir by mutableStateOf(saveDir)
        private set
    var taskIds by mutableStateOf(taskIds)
        private set
    internal var awaitingReply = false
    internal val removal = BatchRemoval()
    var state by mutableStateOf(state)          // active / done
    val name get() = PAN_PROVIDERS[provider] ?: provider

    fun tasks() = taskIds.mapNotNull { PanEngine.tasks[it] }

    /** 任务事件先到时，只有同一批仍在等的申请才能补齐原卡片和备份选择。 */
    internal fun confirmReceipt(provider: String, title: String, url: String, dir: String, ids: List<String>): Boolean {
        if (!awaitingReply || removal.waiting || removal.failed || this.provider != provider ||
            ids.size != taskIds.size || ids.toSet() != taskIds.toSet()) return false
        awaitingReply = false
        this.title = title
        this.url = url
        saveDir = dir
        taskIds = ids
        return true
    }

    fun toJson(): JSONObject = JSONObject().put("id", id).put("provider", provider).put("title", title).put("url", url)
        .put("saveDir", saveDir).put("taskIds", JSONArray(taskIds)).put("ts", ts).put("state", state)

    companion object {
        fun from(o: JSONObject) = PanBatch(o.getLong("id"), o.optString("provider"), o.optString("title"), o.optString("url"),
            o.optString("saveDir"), o.optJSONArray("taskIds")?.let { a -> List(a.length()) { a.getString(it) } } ?: emptyList(),
            o.optLong("ts"), o.optString("state", "active"))
    }
}

/** total / done 数的是任务；files 数的是文件（BT 种子一个任务里有好几个文件） */
data class BatchStats(val total: Int, val done: Int, val failed: Int, val running: Int, val queued: Int, val paused: Int,
                      val size: Long, val downloaded: Long, val speed: Long, val verified: Int, val phase: String,
                      val files: Int = total, val heldByNet: Int = 0, val error: String = "", val needLogin: Boolean = false,
                      val listFailed: Boolean = false) {
    val active get() = running + queued
    internal fun waitingForList(expected: Int, alive: Boolean, loaded: Boolean) =
        !alive || (!loaded && total < expected)
    /** 重连时可能只收到几条进度更新，不能用它们代表整批，也不能据此操作整批。 */
    internal fun forDisplay(expected: Int, alive: Boolean, loaded: Boolean, failed: Boolean): BatchStats =
        if (waitingForList(expected, alive, loaded))
            BatchStats(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, "", listFailed = alive && failed)
        else this
    val progress get() = if (size > 0) (downloaded.toFloat() / size).coerceIn(0f, 1f) else if (total > 0 && done == total) 1f else 0f
    val eta get() = if (speed > 0 && size > downloaded) (size - downloaded) / speed else 0L
}

/** loggedIn：本机存着登录信息；checked：这次运行里问过网盘；expired：网盘说登录已经失效；offline：刚去问过，没连上 */
data class PanAccount(val provider: String, val name: String, val loggedIn: Boolean, val nickname: String, val vip: String,
                      val note: String, val expiresAt: Long, val checked: Boolean = false, val expired: Boolean = false,
                      val offline: Boolean = false) {
    internal fun afterCheck(result: JSONObject?): PanAccount {
        // 没问到、答非所问都不能清掉原登录，也不能据此判断已经失效。
        if (result == null || result.optString("provider") != provider || !result.optBoolean("loggedIn"))
            return copy(offline = true)
        return from(result)
    }

    companion object {
        fun from(o: JSONObject) = PanAccount(o.optString("provider"), o.optString("providerName"), o.optBoolean("loggedIn"),
            o.optString("nickname"), o.optString("vip"), o.optString("note"), o.optLong("expiresAt"),
            o.optBoolean("checked"), o.optBoolean("expired"))
    }
}

/** 正在登录的网盘（界面据此显示登录窗口）：扫二维码，或者在浏览器里授权（web，PikPak） */
class PanLogin(val provider: String) {
    val web = provider in PAN_BROWSER_LOGIN
    /** 授权页的网址；授权完跳不回来时用的另一个网址（没有时为空） */
    var link by mutableStateOf("")
    var link2 by mutableStateOf("")
    var qrId by mutableStateOf("")
    var image by mutableStateOf<androidx.compose.ui.graphics.ImageBitmap?>(null)
    var png: ByteArray? = null
    var hint by mutableStateOf("")
    var status by mutableStateOf("正在获取二维码…")
    var expired by mutableStateOf(false)
    val name get() = PAN_PROVIDERS[provider] ?: provider
    /** 「登录百度网盘」「登录 PikPak」（英文名前面空一格） */
    val title get() = if (web) "登录 $name" else "登录$name"
}

/** 首页 / 下载页 / 设置里和网盘有关的状态与操作（MainViewModel 持有一份）。 */
class PanModel(private val vm: MainViewModel, private val app: Application) {
    val shares = mutableStateListOf<PanShare>()
    private val transfers = (app as LinkApplication).transfers
    val batches = transfers.batches
    private val token = Any()
    var accounts by mutableStateOf(listOf<PanAccount>())
        private set
    private var accountReadSeq = 0
    private var checkSeq = 0
    var checkingAccounts by mutableStateOf(false)
        private set
    private var signing by mutableStateOf<PanLogin?>(null)
    var login: PanLogin?
        get() = signing
        set(v) { signing = v; if (v == null) CloudKeepAlive.signedIn() }
    var captcha by mutableStateOf<JSONObject?>(null)
    var captchaBusy by mutableStateOf(false)        // 正在换一张验证码
    private val seq = AtomicLong(1)
    private var started = false

    companion object {
        private val PAN_URL = Regex("^(?:https?://(?:(?:pan|yun)\\.baidu\\.com/(?:s/|p/s/|share/|wap/)|pan\\.quark\\.cn/s/" +
            "|(?:www\\.)?(?:123pan\\.com|123pan\\.cn|123684\\.com|123865\\.com|123912\\.com|123592\\.com)/s/" +
            "|\\d+\\.share\\.123pan\\.cn/|mega\\.(?:nz|co\\.nz|io)/|(?:www\\.)?mypikpak\\.(?:com|net)/s/)" +
            "|magnet:\\?|https?://[^?#\\s]+\\.torrent(?:[?#]|$))", RegexOption.IGNORE_CASE)      // 磁力 / 种子网址交给 BT
        private val PAN_TEXT = Regex("(?:pan|yun)\\.baidu\\.com/|pan\\.quark\\.cn/s/|123pan\\.c(?:om|n)|123684\\.com|123865\\.com" +
            "|123912\\.com|123592\\.com|mega\\.(?:nz|co\\.nz|io)/|mypikpak\\.(?:com|net)/s/|magnet:\\?|\\.torrent\\b", RegexOption.IGNORE_CASE)

        /** 一个分享的编号（判断是不是已经在列表里） */
        fun linkKey(link: JSONObject) = "${link.optString("provider")}:${link.optString("id")}"

        fun isPanUrl(url: String) = PAN_URL.containsMatchIn(url)
        fun hasPanLink(text: String) = PAN_TEXT.containsMatchIn(text)
    }

    init {
        PanEngine.attach(token)
        PanEngine.onMessage = { vm.toast(it) }
        PanEngine.onTasks = { vm.tg.onTasks(it) }
        PanEngine.onCaptcha = { fetchCaptcha() }
        PanEngine.onAddProgress = { p ->
            val sid = p.optString("sessionId")
            shares.firstOrNull { it.adding && it.session == sid }?.let {
                it.addNote = "正在读取文件夹：已读 ${p.optInt("folders")} 个，找到 ${p.optInt("files")} 个文件"
            }
            shares.firstOrNull { it.treeLoading && it.session == sid }?.let {      // 搜索时读取全部文件夹
                it.treeNote = "正在读取文件夹：已读 ${p.optInt("folders")} 个…"
            }
        }
        PanEngine.onListProgress = { onListProgress(it) }
        PanEngine.onTgScanProgress = { vm.tg.onScanProgress(it) }
        PanEngine.onReady = { onReady() }
        PanEngine.start(app)
    }

    fun detach() = PanEngine.detach(token)

    /** 同一进程重新开页面时，引擎不会再发一次 ready。等 Telegram 页面也建好再读状态。 */
    fun reconnect() {
        if (!PanEngine.alive) return
        started = true
        onReady()
        fetchCaptcha()    // 上个页面退出到接手之间，可能已有下载停在等验证码
    }

    fun keepRunning() = transfers.keepRunning()
    fun stats(b: PanBatch) = transfers.stats(b).forDisplay(b.taskIds.size, PanEngine.alive,
        PanEngine.tasksLoaded, PanEngine.listFailed)

    private fun onReady() {
        PanEngine.takeLoginWarning().takeIf { it.isNotEmpty() }?.let { vm.toast(it) }
        refreshAccounts()
        vm.tg.onReady()
        if (!started) {
            started = true
            // 上次就已经全部下完的批次：和视频一样，重新打开 App 后不再列在「下载」页
            batches.filter { it.state == TaskStatus.DONE && !(app as LinkApplication).cloud.needsBackup(it.id) }
                .forEach { delete(it, false) }
        }
    }

    // ---------------------------------------------------------------- 首页：分享卡片
    /** 加入识别到的分享（已经在列表里的不重复加，上次没打开的再打开一次），返回开始解析的个数 */
    fun addShares(links: List<JSONObject>, batch: Int): Int {
        var n = 0
        var again = 0
        for (link in links) {
            val old = shares.firstOrNull { it.key == linkKey(link) }
            if (old != null) {
                if (old.state in setOf("error", "password")) { open(old, link.optString("pwd").ifEmpty { old.pwd }); again++ }
                continue
            }
            val s = PanShare(seq.getAndIncrement(), link, batch)
            shares.add(n, s)
            open(s)
            n++
        }
        return n + again
    }

    fun open(s: PanShare, pwd: String = s.pwd) {
        s.stageSeq++
        s.setStage(null)
        s.repeatBatch = ""
        PanEngine.retryIfNeeded()
        s.pwd = pwd
        s.state = "opening"
        s.error = ""
        if (s.treeReq != 0L) PanEngine.cancel(s.treeReq)
        s.treeReq = 0
        s.treeLoading = false
        if (s.session.isNotEmpty()) PanEngine.call("closeShare", JSONObject().put("sessionId", s.session))
        s.session = ""
        s.req = PanEngine.call("openShare", JSONObject().put("link", s.link).put("pwd", pwd)) { r, e ->
            s.req = 0
            val res = r as? JSONObject
            when {
                e.isNotEmpty() || res == null -> { s.state = "error"; s.error = e.message.ifEmpty { "打开分享失败" } }
                res.optBoolean("needPassword") -> {
                    s.state = "password"
                    s.pwdLabel = res.optString("passwordLabel").ifEmpty { "提取码" }
                    s.pwdWrong = res.optBoolean("wrongPassword")
                }
                else -> {
                    s.session = res.optString("sessionId")
                    s.note = res.optString("downloadNote")
                    val entries = res.optJSONArray("entries") ?: JSONArray()
                    s.roots.clear()
                    for (i in 0 until entries.length()) s.roots.add(PanNode(entries.getJSONObject(i), 0, null))
                    s.query = ""
                    s.treeNote = ""
                    s.treeAsked.clear()
                    s.autoOpen.clear()
                    s.title = res.optString("title").ifEmpty { s.roots.firstOrNull()?.name ?: s.link.optString("url") }
                    s.state = "list"
                    recordParse(s)
                }
            }
        }
    }

    /** 分享打开成功：记一条解析记录（历史记录页 + 网盘分区，以后点一下就能重新解析） */
    private fun recordParse(s: PanShare) {
        val files = s.roots.filter { !it.isDir }
        val dirs = s.roots.size - files.size
        val size = files.sumOf { maxOf(0L, it.size) }
        val info = listOfNotNull(if (dirs > 0) "$dirs 个文件夹" else null, if (files.isNotEmpty()) "${files.size} 个文件" else null,
            if (size > 0) fmtSize(size) else null).joinToString(" · ")
        vm.viewModelScope.launch(Dispatchers.IO) {
            runCatching {
                PyBridge.parseAdd("pan", "pan:${s.provider}:${s.linkId}", s.title, s.name, "", s.shareUrl(), info, s.roots.size, size)
            }
            vm.afterParseRecorded()
        }
    }

    fun remove(s: PanShare) {
        if (s.req != 0L) PanEngine.cancel(s.req)
        if (s.treeReq != 0L) PanEngine.cancel(s.treeReq)
        if (s.session.isNotEmpty()) PanEngine.call("closeShare", JSONObject().put("sessionId", s.session))
        shares.remove(s)
    }

    fun clear() = shares.toList().forEach { remove(it) }

    // ---- 文件树
    fun expand(s: PanShare, n: PanNode) {
        if (!n.isDir) return
        n.expanded = !n.expanded
        if (!n.expanded || n.loaded || n.loading) return
        n.loading = true
        n.loadNote = ""
        PanEngine.call("listDir", JSONObject().put("sessionId", s.session).put("dirId", n.id)) { r, e ->
            n.loading = false
            n.loadNote = ""
            if (e.isNotEmpty()) {
                n.listingFailed()
                vm.toast(if (n.children.isEmpty() || e.expired) "读取文件夹失败：$e" else "文件夹未读完，重新展开可重试：$e")
                if (e.expired) open(s)
                return@call
            }
            if (n.finishListing(r as? JSONArray ?: JSONArray())) {
                vm.toast("文件夹内容有变化，请重新勾选这个文件夹里的文件")
            }
            updateUp(if (n.children.isEmpty()) n.parent else n)
        }
    }

    /** 大文件夹（几千个文件）要分很多页读：第一页一到就先显示出来，之后在文件夹那一行显示读到了多少 */
    private fun onListProgress(p: JSONObject) {
        val sid = p.optString("sessionId")
        val s = shares.firstOrNull { it.session.isNotEmpty() && it.session == sid } ?: return
        val n = findNode(s.roots, p.optString("dirId")) ?: return
        if (!n.loading || n.loaded) return
        val loaded = p.optInt("loaded")
        val total = p.optInt("total")
        n.loadNote = if (total > 0) "读取中 $loaded/$total" else "读取中 $loaded 项"
        val arr = p.optJSONArray("entries") ?: return
        if (n.children.isNotEmpty()) return
        for (i in 0 until arr.length()) n.children.add(n.child(arr.getJSONObject(i)))
    }

    private fun findNode(list: List<PanNode>, id: String): PanNode? {
        for (n in list) {
            if (n.id == id) return n
            if (n.children.isNotEmpty()) findNode(n.children, id)?.let { return it }
        }
        return null
    }

    fun toggle(n: PanNode) {
        setDown(n, if (n.state == ToggleableState.On) ToggleableState.Off else ToggleableState.On)
        updateUp(n.parent)
    }

    private fun setDown(n: PanNode, st: ToggleableState) {
        n.state = st
        n.restState = st
        n.children.forEach { setDown(it, st) }
    }

    private fun updateUp(p: PanNode?) {
        if (p == null || p.children.isEmpty()) return
        p.state = when {
            p.children.all { it.state == ToggleableState.On } -> ToggleableState.On
            p.children.all { it.state == ToggleableState.Off } -> ToggleableState.Off
            else -> ToggleableState.Indeterminate
        }
        updateUp(p.parent)
    }

    /** 全选 / 全不选；搜索时只管搜到的那些 */
    fun setAll(s: PanShare, on: Boolean) {
        val st = if (on) ToggleableState.On else ToggleableState.Off
        if (s.q.isEmpty()) s.roots.forEach { setDown(it, st) }
        else matches(s).forEach { setDown(it, st); updateUp(it.parent) }
    }

    // ---- 搜索（网盘文件太多时按文件名找）
    fun search(s: PanShare, text: String) {
        s.query = text
        if (s.q.isEmpty()) {
            s.autoOpen.forEach { it.expanded = false }
            s.autoOpen.clear()
            return
        }
        // 还没读过的文件夹（每一层）一次读完，读完再搜一遍
        val need = unloadedDirs(s.roots, ArrayList()).filter { it !in s.treeAsked }
        if (need.isNotEmpty() && s.treeReq == 0L && s.session.isNotEmpty()) {
            s.treeAsked.addAll(need)
            s.treeLoading = true
            s.treeNote = "正在读取文件夹…"
            s.treeReq = PanEngine.call("listTree", JSONObject().put("sessionId", s.session).put("ids", JSONArray(need))) { r, e ->
                s.treeReq = 0
                s.treeLoading = false
                if (e.isNotEmpty()) {
                    s.treeNote = "有的文件夹没读出来：$e"
                    return@call
                }
                val res = r as? JSONObject ?: JSONObject()
                fill(s.roots, res.optJSONObject("dirs") ?: JSONObject())
                s.treeNote = when {
                    res.optBoolean("truncated") -> "文件太多，只搜了前 2 万个"
                    res.optInt("failed") > 0 -> "${res.optInt("failed")} 个文件夹没读出来"
                    else -> ""
                }
                if (s.q.isNotEmpty()) openHits(s)
            }
        }
        openHits(s)
    }

    private fun unloadedDirs(list: List<PanNode>, out: MutableList<String>): List<String> {
        for (n in list) if (n.isDir) {
            if (n.loaded || n.loading || n.children.isNotEmpty()) unloadedDirs(n.children, out) else out.add(n.id)
        }
        return out
    }

    /** 把 listTree 读出来的内容（文件夹 ID → 里面的条目）填进还没读过的文件夹，一层层往下 */
    private fun fill(list: List<PanNode>, dirs: JSONObject) {
        for (n in list) {
            if (!n.isDir) continue
            if (!n.loaded && !n.loading && n.children.isEmpty()) {
                val arr = dirs.optJSONArray(n.id) ?: continue
                n.loaded = true
                for (i in 0 until arr.length()) n.children.add(n.child(arr.getJSONObject(i)))
            }
            fill(n.children, dirs)
        }
    }

    /** 里面有搜到东西的文件夹自动展开（文件夹本身名字搜到时不往里展开，和电脑版一样） */
    private fun openHits(s: PanShare) {
        val q = s.q
        fun walk(list: List<PanNode>, showAll: Boolean): Boolean {
            var any = false
            for (n in list) {
                val hit = q in n.lname
                val inner = n.children.isNotEmpty() && walk(n.children, showAll || hit)
                if (inner && !hit && !showAll && !n.expanded) {
                    n.expanded = true
                    s.autoOpen.add(n)
                }
                if (hit || inner) any = true
            }
            return any
        }
        walk(s.roots, false)
    }

    /** 搜到的条目（文件夹名字搜到时就是文件夹本身，不再往里找） */
    fun matches(s: PanShare): List<PanNode> {
        val q = s.q
        val out = ArrayList<PanNode>()
        fun walk(list: List<PanNode>) {
            for (n in list) if (q in n.lname) out.add(n) else if (n.isDir) walk(n.children)
        }
        if (q.isNotEmpty()) walk(s.roots)
        return out
    }

    /** 搜到几个（每一层都算，和电脑版一样） */
    fun hitCount(s: PanShare): Int {
        val q = s.q
        fun count(list: List<PanNode>): Int = list.sumOf { (if (q in it.lname) 1 else 0) + count(it.children) }
        return if (q.isEmpty()) 0 else count(s.roots)
    }

    /** 只勾搜到的，别的全部取消 */
    fun selectOnly(s: PanShare) {
        val hits = matches(s)
        s.roots.forEach { setDown(it, ToggleableState.Off) }
        hits.forEach { setDown(it, ToggleableState.On); updateUp(it.parent) }
    }

    /** 勾选的条目（整个勾上的文件夹只给文件夹本身，由引擎展开） */
    fun picked(s: PanShare): List<PanNode> {
        val out = ArrayList<PanNode>()
        fun walk(list: List<PanNode>) {
            for (n in list) when (n.state) {
                ToggleableState.On -> out.add(n)
                ToggleableState.Indeterminate -> walk(n.children)
                else -> {}
            }
        }
        walk(s.roots)
        return out
    }

    /** 文件树里现在能看到的行（展开的文件夹带上里面的内容）。
     *  搜索中：只有名字里有搜索词的和它们的上级文件夹；文件夹名字搜到时里面的照常显示（展开了才看得到） */
    fun visible(s: PanShare): List<PanNode> {
        val out = ArrayList<PanNode>()
        val q = s.q
        if (q.isNotEmpty()) {
            val below = HashSet<PanNode>()      // 里面（任意一层）有搜到的东西的文件夹
            fun mark(list: List<PanNode>): Boolean {
                var any = false
                for (n in list) {
                    val inner = n.children.isNotEmpty() && mark(n.children)
                    if (inner) below.add(n)
                    if (inner || q in n.lname) any = true
                }
                return any
            }
            mark(s.roots)
            fun walk(list: List<PanNode>, showAll: Boolean) {
                for (n in list) {
                    val hit = q in n.lname
                    if (!showAll && !hit && n !in below) continue
                    out.add(n)
                    if (n.expanded) walk(n.children, showAll || hit)
                }
            }
            walk(s.roots, false)
            return out
        }
        fun walk(list: List<PanNode>) {
            for (n in list) {
                out.add(n)
                if (n.expanded) walk(n.children)
            }
        }
        walk(s.roots)
        return out
    }

    /** 勾选的文件各有多大（点开过的文件夹连里面的一起算），以及几个文件夹没读过、不知道里面多大 */
    fun pickedSizes(s: PanShare): Pair<List<Long>, Int> {
        val sizes = ArrayList<Long>()
        var unknown = 0
        fun walk(list: List<PanNode>) {
            for (n in list) {
                if (n.state == ToggleableState.Off) continue
                if (!n.isDir) { sizes.add(maxOf(0L, n.size)); continue }
                if (!n.loaded) unknown++
                walk(n.children)
            }
        }
        walk(s.roots)
        return sizes to unknown
    }

    /** 问引擎：勾选的这些要不要先转存到自己网盘、空间够不够（文字由引擎写，电脑和手机用同一份） */
    fun askStage(s: PanShare, sizes: List<Long>, folders: Int) {
        val seq = ++s.stageSeq
        PanEngine.call("stageNote", JSONObject().put("sessionId", s.session).put("sizes", JSONArray(sizes)).put("folders", folders)) { r, e ->
            if (e.isNotEmpty() || seq != s.stageSeq || s !in shares || s.state != "list") return@call
            s.setStage(r as? JSONObject ?: return@call)
            if (s.stageLogin && accounts.any { it.provider == s.provider && it.loggedIn && !it.expired }) refreshAccounts()
        }
    }

    // ---- 下载
    /** BT 种子放在「下载/链接解析下载器/BT 种子」（和「网盘」「Telegram」并列），网盘的在「网盘/<网盘名>」 */
    fun saveDir(provider: String) = if (provider == "torrent") File(PanEngine.downloadRoot().parentFile, "BT 种子").path
        else File(PanEngine.downloadRoot(), PAN_PROVIDERS[provider] ?: provider).path

    fun download(s: PanShare, repeat: String = "") {
        if (s.adding || s.state != "list") return
        s.repeatBatch = ""
        incompleteSelection(s.roots)?.let { vm.toast(it); return }
        val picked = picked(s)
        if (picked.isEmpty()) { vm.toast("还没有勾选要下载的文件"); return }
        if (s.note.isNotEmpty()) { vm.toast(s.note); return }
        if (s.stageBlocked) { vm.toast(s.stage); return }
        val dir = File(saveDir(s.provider))
        if (!dir.isDirectory && !dir.mkdirs()) {
            vm.toast("没法写入「下载/${Storage.FOLDER}/网盘」：请在系统设置里允许本应用使用存储空间")
            return
        }
        s.adding = true
        s.addNote = "正在添加…"
        // BT：一个种子一个任务，标题就是种子名（下下来就是这个名字的文件夹）
        val title = if (s.provider == "torrent") s.title.ifEmpty { picked[0].name }
            else if (picked.size == 1) picked[0].name else "${s.title.ifEmpty { picked[0].name }} 等 ${picked.size} 项"
        val owner = vm.cloud.wantedAccount
        val entries = JSONArray(picked.map { it.entry })
        val addedBatch = transfers.Addition(s.provider, title, s.shareUrl(), dir.path, owner)
        s.req = PanEngine.call("addShareTasks", JSONObject().put("sessionId", s.session).put("entries", entries)
            .put("saveDir", dir.path).put("repeatBatch", repeat), save = addedBatch::save) { r, e ->
            s.req = 0
            s.adding = false
            s.addNote = ""
            if (e.isNotEmpty()) {
                if (e.expired) { vm.toast("解析结果过期了，已重新打开分享，请再点一次下载"); open(s) }
                else vm.toast("未能确认添加：$e")
                return@call
            }
            val res = r as? JSONObject ?: return@call
            s.repeatBatch = res.optString("duplicate")
            if (s.repeatBatch.isNotEmpty()) return@call
            val added = res.optJSONArray("added") ?: JSONArray()
            val errors = res.optJSONArray("errors")?.length() ?: 0
            if (added.length() == 0) { vm.toast("没有加入任何文件" + if (errors > 0) "：${res.getJSONArray("errors").getString(0)}" else ""); return@call }
            val b = addedBatch.batch ?: return@call
            if (b.id !in s.batchIds) s.batchIds.add(b.id)
            vm.toast(if (s.provider == "torrent") "✓ 已开始下载：$title，进度在通知栏"
                     else "✓ 已开始下载 ${b.taskIds.size} 个文件，进度在通知栏" + if (errors > 0) "（$errors 个没加进去）" else "")
        }
    }

    // ---------------------------------------------------------------- 批次（下载页）
    private fun ids(b: PanBatch, vararg statuses: String) = b.tasks().filter { it.status in statuses }.map { it.id }

    fun pause(b: PanBatch) {
        val list = ids(b, TaskStatus.RUNNING, TaskStatus.QUEUED)
        NetGuard.userPausedPan(list)           // 用户自己暂停的：连回 Wi-Fi 时不替用户继续
        PanEngine.call("pauseMany", JSONObject().put("ids", JSONArray(list)))
    }

    fun resume(b: PanBatch) {
        // 在移动数据下，自己暂停的先等 Wi-Fi 或询问（和新加的下载一样），已经写着等 Wi-Fi 的才算同意用流量。
        val list = NetGuard.userResumedPan(ids(b, TaskStatus.PAUSED, TaskStatus.FAILED))
        if (list.isNotEmpty()) PanEngine.call("resumeMany", JSONObject().put("ids", JSONArray(list)))
        DownloadService.start(app)
    }

    fun retryTask(t: PanTask) {
        if (NetGuard.userResumedPan(listOf(t.id)).isEmpty()) return
        PanEngine.call("resume", JSONObject().put("id", t.id))
        DownloadService.start(app)
    }

    /** 删除这一批任务；deleteFiles：连同已下载的文件一起删 */
    fun delete(b: PanBatch, deleteFiles: Boolean) {
        transfers.remove(b, deleteFiles) { paths ->
            shares.forEach { it.batchIds.remove(b.id) }
            if (b.provider == TG_PROVIDER && paths.isNotEmpty()) vm.tg.onFilesDeleted(paths)
        }
    }

    /** 「清除已结束」：全部下完的批次从列表移除（文件保留） */
    fun clearFinished() = batches.filter { it.state == TaskStatus.DONE }.forEach { delete(it, false) }

    val anyActive get() = PanEngine.activeCount > 0

    // ---------------------------------------------------------------- 账号 / 扫码登录
    /** check：再去问每个登录过的网盘，登录还有没有效（打开设置页时）。以前只看本机存没存，早就失效了也写着「已登录」 */
    fun refreshAccounts(check: Boolean = false) {
        val seq = ++accountReadSeq
        PanEngine.call("accounts") { r, _ ->
            if (seq != accountReadSeq) return@call
            val arr = r as? JSONArray ?: return@call
            checkSeq++
            checkingAccounts = false
            accounts = List(arr.length()) { PanAccount.from(arr.getJSONObject(it)) }
            if (check) checkAccounts(force = false)
        }
    }

    fun recheckAccounts() {
        if (!checkingAccounts) checkAccounts(force = true)
    }

    /** 打开设置沿用引擎缓存，点「重新检查网盘登录」才强制再问。 */
    private fun checkAccounts(force: Boolean) {
        val seq = ++checkSeq
        val saved = accounts.filter { it.loggedIn && it.provider in PAN_LOGIN_PROVIDERS }
        var pending = saved.size
        checkingAccounts = pending > 0
        for (was in saved) {
            val provider = was.provider
            PanEngine.call("refreshAccount", JSONObject().put("provider", provider).put("force", force)) { r, e ->
                if (seq != checkSeq) return@call // 换过账号，不能让上一次检查的回信覆盖它。
                checkingAccounts = --pending > 0
                val got = was.afterCheck((r as? JSONObject)?.takeIf { e.isEmpty() })
                accounts = accounts.map { if (it === was) got else it }
                if (was.expired != got.expired) recheckShares(provider)
            }
        }
    }

    /** 登录状态变了：已经打开的分享重新看一下能不能下 */
    private fun recheckShares(provider: String) = shares.filter { it.provider == provider && it.state == "list" }.forEach { s ->
        val session = s.session
        s.stageSeq++
        PanEngine.call("downloadNote", JSONObject().put("sessionId", session)) { r, e ->
            if (s.session != session || s !in shares) return@call
            if (e.isNotEmpty()) open(s) else {
                s.stageSeq++
                s.setStage(null)
                s.note = (r as? String).orEmpty()
                s.stageAgain++
            }
        }
    }

    fun startLogin(provider: String) {
        PanEngine.retryIfNeeded()
        if (!PanEngine.alive) { vm.toast(PanEngine.error.ifEmpty { "网盘解析组件还没启动好，请稍后再试" }); return }
        val l = PanLogin(provider)
        login = l
        requestQr(l)
    }

    fun requestQr(l: PanLogin) {
        l.status = if (l.web) "正在连接 ${l.name}…" else "正在获取二维码…"
        l.expired = false
        l.image = null
        l.link = ""
        l.link2 = ""
        PanEngine.call("startQR", JSONObject().put("provider", l.provider)) { r, e ->
            val o = r as? JSONObject
            if (e.isNotEmpty() || o == null) { l.status = (if (l.web) "连不上：" else "获取二维码失败：") + e; l.expired = true; return@call }
            l.qrId = o.optString("id")
            l.hint = o.optString("hint")
            if (l.web) {
                l.link = o.optString("link")
                l.link2 = o.optString("link2")
                l.status = "等你在浏览器里授权…"
                return@call
            }
            val bytes = runCatching { android.util.Base64.decode(o.optString("image").substringAfter(","), android.util.Base64.DEFAULT) }.getOrNull()
            l.png = bytes
            l.image = bytes?.let { android.graphics.BitmapFactory.decodeByteArray(it, 0, it.size)?.asImageBitmap() }
            l.status = "等待扫码…"
        }
    }

    /** 打开 PikPak 的授权页。授权完浏览器会跳回本 App 在本机开的临时地址，所以这时候 App 不能被系统冻结（前台服务保持运行） */
    fun openLogin(l: PanLogin, url: String) {
        CloudKeepAlive.signingIn(l.name)
        DownloadService.start(app)
        if (openBrowser(app, url)) return
        CloudKeepAlive.signedIn()
        vm.toast("打不开浏览器：手机上没有装浏览器，或者被停用了")
    }

    /** 查一次扫码结果（登录窗口每 2 秒调一次） */
    fun pollQr(l: PanLogin) {
        if (l.qrId.isEmpty() || l.expired || login !== l) return
        PanEngine.call("pollQR", JSONObject().put("provider", l.provider).put("qrId", l.qrId)) { r, e ->
            if (login !== l) return@call
            val o = r as? JSONObject
            if (e.isNotEmpty() || o == null) { l.status = "查询失败：$e"; return@call }
            when (o.optString("state")) {
                "waiting" -> l.status = if (l.web) "等你在浏览器里授权…" else "等待扫码…"
                "scanned" -> l.status = "已扫码，请在手机上确认登录"
                "expired" -> { l.status = if (l.web) "等得太久，这次登录已经失效" else "二维码已过期"; l.expired = true }
                "rejected" -> {
                    l.status = o.optString("message").ifEmpty { if (l.web) "没有登录成功" else "已在手机上取消" }
                    l.expired = true
                }
                "confirmed" -> loggedIn(l.provider, o.optJSONObject("account"))
            }
            if (l.expired) CloudKeepAlive.signedIn()
        }
    }

    fun loginToken(provider: String, token: String) {
        PanEngine.call("loginToken", JSONObject().put("provider", provider).put("token", token.trim())) { r, e ->
            if (e.isNotEmpty()) vm.toast("登录失败：$e") else loggedIn(provider, r as? JSONObject)
        }
    }

    private fun loggedIn(provider: String, acc: JSONObject?) {
        login = null
        val who = acc?.optString("nickname").orEmpty()
        val vip = acc?.optString("vip").orEmpty()
        vm.toast("✓ 已${PanLogin(provider).title}" + (if (who.isNotEmpty()) "：$who" else "") + (if (vip.isNotEmpty()) "（$vip）" else ""))
        refreshAccounts()
        recheckShares(provider)
        // 之前因为没登录、登录失效而失败的：登录好了接着下，不用一个个点重试。不是用户自己点的继续：正在用流量的话，流量保护照样先拦下来问
        val loginId = acc?.optString("loginId")?.takeIf { it.isNotEmpty() } ?: return
        NetGuard.afterLogin(provider, PanEngine.tasks.values, pause = { ids ->
            NetGuard.holdAfterLogin(provider, loginId, ids)
        }) { again ->
            PanEngine.call("resumeMany", JSONObject().put("ids", JSONArray(again)).put("provider", provider).put("loginId", loginId))
            runCatching { DownloadService.start(app) }      // 人还在网盘 App 里扫码时，安卓 12 起可能不让从后台启动
        }
    }

    fun logout(provider: String) {
        NetGuard.loggedOut(provider)
        PanEngine.call("logout", JSONObject().put("provider", provider)) { _, _ -> refreshAccounts() }
    }

    // ---------------------------------------------------------------- 验证码
    private fun fetchCaptcha() {
        if (captcha != null && !captchaBusy) return
        PanEngine.call("pendingCaptchas") { r, _ ->
            val arr = r as? JSONArray ?: return@call
            if (arr.length() > 0 && (captcha == null || captchaBusy)) { captcha = arr.getJSONObject(0); captchaBusy = false }
        }
    }

    /** 看不清，换一张（不算答错）。新图来之前窗口留着 */
    fun refreshCaptcha() {
        val c = captcha ?: return
        if (captchaBusy) return
        captchaBusy = true
        PanEngine.call("refreshCaptcha", JSONObject().put("id", c.optString("id"))) { _, err ->
            if (err.isNotEmpty()) { captcha = null; captchaBusy = false; fetchCaptcha() }        // 等太久，这张已经作废
        }
    }

    fun answerCaptcha(code: String?) {
        val c = captcha ?: return
        captcha = null
        captchaBusy = false
        if (code.isNullOrBlank()) PanEngine.call("cancelCaptcha", JSONObject().put("id", c.optString("id")))
        else PanEngine.call("submitCaptcha", JSONObject().put("id", c.optString("id")).put("code", code.trim()))
        fetchCaptcha()      // 可能还有下一个
    }

    // ---------------------------------------------------------------- 网盘下载设置
    fun setting(key: String): Int = PanEngine.settings.optInt(key)

    fun changeSetting(key: String, value: Int) {
        val st = JSONObject(PanEngine.settings.toString()).put(key, value)
        PanEngine.call("saveSettings", JSONObject().put("settings", st)) { r, e ->
            if (e.isNotEmpty()) vm.toast("保存失败：$e")
            refreshSettings()
        }
    }

    var settingsVersion by mutableStateOf(0)
        private set

    private fun refreshSettings() {
        PanEngine.call("getSettings") { r, _ ->
            (r as? JSONObject)?.let { PanEngine.updateSettings(it); settingsVersion++ }
        }
    }
}
