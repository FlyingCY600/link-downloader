package com.videodl.app

import android.app.Application
import android.graphics.BitmapFactory
import android.os.Environment
import android.util.Base64
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshots.SnapshotStateList
import androidx.compose.ui.graphics.ImageBitmap
import androidx.compose.ui.graphics.asImageBitmap
import androidx.lifecycle.viewModelScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import org.json.JSONArray
import org.json.JSONObject
import java.io.File

/** 扫描分类（顺序就是界面里的顺序）；post = 链接指向的那条消息 */
val TG_KINDS = listOf("video", "audio", "voice", "round", "file")
val TG_KIND_NAMES = linkedMapOf("post" to "这条消息", "video" to "视频", "audio" to "音频", "voice" to "语音",
    "round" to "视频消息", "file" to "文件")
const val TG_PROVIDER = "telegram"
const val TG_BATCH = 100

fun dataUriBitmap(uri: String): ImageBitmap? = if (uri.isEmpty()) null else runCatching {
    val bytes = Base64.decode(uri.substringAfter(","), Base64.DEFAULT)
    BitmapFactory.decodeByteArray(bytes, 0, bytes.size)?.asImageBitmap()
}.getOrNull()

internal fun telegramFileMatches(folder: String, name: String, paths: Set<String>): Boolean =
    folder.isNotEmpty() && File(folder, name).path in paths

/** 频道里的一个文件（扫描结果的一行）。 */
class TgItem(o: JSONObject) {
    val id: String = o.optString("id")
    val msgId = o.optInt("msgId")
    val kind: String = o.optString("kind")
    val name: String = o.optString("name")
    val title: String = o.optString("title").ifEmpty { name }
    val caption: String = o.optString("caption")
    val size = o.optLong("size", -1)
    val duration = o.optInt("duration")
    val width = o.optInt("width")
    val height = o.optInt("height")
    val mime: String = o.optString("mime")
    val date = o.optLong("date")
    private val thumbUri: String = o.optString("thumb")
    val thumb: ImageBitmap? by lazy { dataUriBitmap(thumbUri) }
    var checked by mutableStateOf(false)
    /** "" / queued 已加入下载 / done 已下载（保存位置里已经有这个文件） */
    var state by mutableStateOf("")
    var open by mutableStateOf(false)
}

class TgScan {
    var loaded by mutableIntStateOf(0)
    var total by mutableIntStateOf(0)
    var done by mutableStateOf(false)
}

/** 首页里的一个 Telegram 频道（或其中的一条消息）。state：opening / login 要先登录 / error / list */
class TgShare(val seq: Long, val link: JSONObject, override val batch: Int) : ResultCard {
    override val cardKey get() = "t$seq"
    val url: String = link.optString("url")
    var state by mutableStateOf("opening")
    var error by mutableStateOf("")
    var res by mutableStateOf<JSONObject?>(null)
    var session = ""
    var title by mutableStateOf(url)
    var avatar by mutableStateOf<ImageBitmap?>(null)
    val counts = mutableStateMapOf<String, Int>()
    val items = mutableStateMapOf<String, SnapshotStateList<TgItem>>()
    val byId = HashMap<String, TgItem>()
    val scans = mutableStateMapOf<String, TgScan>()
    var kind by mutableStateOf("")
    var scanning by mutableStateOf("")
    var scanNote by mutableStateOf("")
    var scanReq = 0L
    var req = 0L
    var filter by mutableStateOf("")
    var adding by mutableStateOf(false)
    var repeatBatch by mutableStateOf("")
    val batchIds = mutableStateListOf<Long>()
    var saveDir = ""
    val key get() = TgModel.linkKey(link)

    fun list(kind: String = this.kind): List<TgItem> = items[kind] ?: emptyList()

    /** 现在列出来的行（按筛选文字过滤） */
    fun visible(): List<TgItem> {
        val f = filter.trim().lowercase()
        val l = list()
        return if (f.isEmpty()) l else l.filter { f in (it.title + " " + it.caption + " " + it.name).lowercase() }
    }

    fun picked(): List<TgItem> {
        val out = LinkedHashMap<String, TgItem>()
        for (k in listOf("post") + TG_KINDS) list(k).forEach { if (it.checked) out.putIfAbsent(it.id, it) }
        return out.values.toList()
    }

    /** 收藏夹没有链接（res 还没拿到时按链接本身判断） */
    val isSaved get() = url == TgModel.SAVED_URL

    /** 消息的链接；和机器人的私聊、收藏夹里的消息没有链接，返回空的 */
    fun messageUrl(it: TgItem): String {
        val r = res ?: return ""
        if (r.optString("kind") in TgModel.PRIVATE_KINDS) return ""
        val user = r.optString("username")
        return if (user.isNotEmpty()) "https://t.me/$user/${it.msgId}" else "https://t.me/c/${r.optLong("peerId")}/${it.msgId}"
    }
}

/** 登录窗口的状态。mode：phone 手机号 / qr 扫码 / api 填 API 凭据 */
class TgLogin(mode: String) {
    var mode by mutableStateOf(mode)
    var stage by mutableStateOf("")          // qr / code / password / done / error
    var qr by mutableStateOf<ImageBitmap?>(null)
    var qrPng: ByteArray? = null
    var qrSeq = -1
    var expiresIn by mutableIntStateOf(0)
    var codeVia by mutableStateOf("")
    var codeLen by mutableIntStateOf(0)
    var nextVia by mutableStateOf("")
    var hint by mutableStateOf("")
    var status by mutableStateOf("")
    var error by mutableStateOf(false)
    var busy by mutableStateOf(false)
}

/** 「我的 Telegram 对话」窗口 */
class TgPicker {
    var dialogs by mutableStateOf<List<JSONObject>?>(null)
    var error by mutableStateOf("")
    var search by mutableStateOf("")
    val checked = mutableStateListOf<String>()
}

/**
 * Telegram 频道 / 群组 / 机器人 / 收藏夹：解析（打开、分类扫描）、登录、下载。和网盘共用后台引擎（PanEngine，Telegram 部分见
 * pan/internal/provider/telegram）；每点一次「下载」是一批任务，和网盘的批次放在一起（PanModel.batches）。
 * 文件存到「下载/链接解析下载器/Telegram/频道名」。
 */
class TgModel(private val vm: MainViewModel, private val app: Application) {
    val shares = mutableStateListOf<TgShare>()
    var status by mutableStateOf(JSONObject())
        private set
    var login by mutableStateOf<TgLogin?>(null)
    var picker by mutableStateOf<TgPicker?>(null)
    private var afterLogin: (() -> Unit)? = null
    private var seq = 1L

    companion object {
        private const val HOST = "(?:https?://)?(?:www\\.)?(?:t|telegram)\\.(?:me|dog)/"
        private val TG_HOST = Regex("^$HOST", RegexOption.IGNORE_CASE)
        private val TG_POST = Regex("[?&]post=(\\d+)(?:&|$)")
        private const val RESERVED = "addstickers|addemoji|addtheme|addlist|share|proxy|socks|login|iv|setlanguage|bg|" +
            "confirmphone|invoice|m|boost|giftcode|contact|nft|auth|web|k|a|z|dl|apps|blog|faq|privacy|tos|api|addstickerset|stickers|emoji"
        private val TG_URL = Regex("^$HOST(?!(?:$RESERVED)(?:[/?#]|$))[A-Za-z0-9_+]", RegexOption.IGNORE_CASE)
        /** 收藏夹（本软件自己定的写法，Telegram 没有收藏夹的链接） */
        const val SAVED_URL = "tg://saved"
        /** 和机器人的私聊、自己的收藏夹：里面的消息没有链接 */
        val PRIVATE_KINDS = setOf("bot", "saved")
        private val TG_TEXT = Regex("$HOST[A-Za-z0-9_+]|tg://(?:resolve|privatepost|join)\\?|$SAVED_URL\\b", RegexOption.IGNORE_CASE)

        fun isTgUrl(url: String) = url.trim().let { it == SAVED_URL || TG_URL.containsMatchIn(it) }
        fun hasTgLink(text: String) = TG_TEXT.containsMatchIn(text)

        fun linkKey(l: JSONObject): String {
            val base = when {
                l.optBoolean("saved") || l.optString("url") == SAVED_URL -> "saved"
                l.optString("username").isNotEmpty() -> "u:" + l.optString("username").lowercase()
                l.optLong("channel") != 0L -> "c:" + l.optLong("channel")
                l.optString("invite").isNotEmpty() -> "i:" + l.optString("invite")
                else -> return pendingKey(l.optString("url"))
            }
            return "$base/${l.optInt("post")}"
        }

        // 引擎启动前只有原网址。按引擎的频道、邀请和消息号分卡，重贴时能找到已有卡片。
        private fun pendingKey(url: String): String {
            val raw = url.trim()
            val fallback = "url:$raw"
            if (!TG_URL.containsMatchIn(raw)) return fallback
            val path = raw.substringBefore('#').substringBefore('?').replaceFirst(TG_HOST, "")
            val parts = path.split('/').filter { it.isNotEmpty() }.toMutableList()
            if (parts.size > 1 && parts.first().equals("s", true)) parts.removeAt(0)
            val first = parts.firstOrNull() ?: return fallback
            if (first.startsWith('+')) return "i:${first.trimStart('+')}/0"
            if (first.equals("joinchat", true)) return parts.getOrNull(1)?.let { "i:$it/0" } ?: fallback
            val privateChannel = first.equals("c", true)
            val base = if (privateChannel) {
                val channel = parts.getOrNull(1)?.toLongOrNull()?.takeIf { it > 0 } ?: return fallback
                "c:$channel"
            } else "u:${first.lowercase()}"
            // 话题链接可能有两段数字，最后一个才是消息号。
            val post = parts.drop(if (privateChannel) 2 else 1).asReversed().firstNotNullOfOrNull {
                it.toIntOrNull()?.takeIf { n -> n > 0 }
            } ?: if (privateChannel) 0 else TG_POST.find(raw.substringBefore('#'))?.groupValues?.get(1)?.toIntOrNull() ?: 0
            return "$base/$post"
        }

        fun safeDirName(name: String): String {
            val s = name.replace(Regex("[\\\\/:*?\"<>|\\u0000-\\u001f]+"), " ").replace(Regex("\\s+"), " ")
                .trim().trimEnd('.', ' ').take(60).trimEnd('.', ' ')
            return s.ifEmpty { "Telegram 频道" }
        }

        fun fmtCount(n: Int): String = if (n >= 10000) {
            "%.1f".format(n / 10000.0).trimEnd('0').trimEnd('.') + " 万"
        } else "$n"
    }

    fun onReady() = refreshStatus()

    fun refreshStatus(then: ((JSONObject) -> Unit)? = null) {
        PanEngine.call("tgStatus") { r, _ ->
            (r as? JSONObject)?.let { status = it }
            then?.invoke(status)
        }
    }

    val loggedIn get() = status.optBoolean("loggedIn")

    // ---------------------------------------------------------------- 首页：频道卡片
    /** 识别文字里的 Telegram 链接（在后台线程调用） */
    fun detect(text: String): List<JSONObject> {
        if (!PanEngine.alive || !hasTgLink(text)) return emptyList()
        val (r, e) = PanEngine.callBlocking("tgDetect", JSONObject().put("text", text))
        val arr = r as? JSONArray
        if (e.isNotEmpty() || arr == null) return emptyList()
        return List(arr.length()) { arr.getJSONObject(it) }
    }

    /** 引擎还没启动好、识别不了时：直接用链接本身（打开时引擎会再解析一遍） */
    fun fallbackLinks(urls: List<String>): List<JSONObject> =
        if (PanEngine.alive) emptyList() else urls.filter { isTgUrl(it) }.map { JSONObject().put("url", it) }

    /** 返回开始打开的个数（上次没打开的又粘贴一次：再打开一次） */
    fun addLinks(links: List<JSONObject>, batch: Int): Int {
        var n = 0
        var again = 0
        for (link in links) {
            val old = shares.firstOrNull { it.key == linkKey(link) }
            if (old != null) {
                if (old.state == "error" || old.state == "login") { open(old); again++ }
                continue
            }
            val s = TgShare(seq++, link, batch)
            shares.add(n, s)
            open(s)
            n++
        }
        return n + again
    }

    fun open(s: TgShare) {
        s.repeatBatch = ""
        PanEngine.retryIfNeeded()
        close(s)
        s.state = "opening"
        s.error = ""
        s.items.clear(); s.byId.clear(); s.scans.clear(); s.counts.clear()
        s.req = PanEngine.call("tgOpen", JSONObject().put("url", s.url)) { r, e ->
            s.req = 0
            if (s !in shares) {
                (r as? JSONObject)?.optString("sessionId")?.takeIf { it.isNotEmpty() }?.let {
                    PanEngine.call("tgClose", JSONObject().put("sessionId", it))
                }
                return@call
            }
            val res = r as? JSONObject
            if (e.isNotEmpty() || res == null) {
                val needLogin = e.login
                s.state = if (needLogin) "login" else "error"
                s.error = e.message.ifEmpty { "打开失败" }
                return@call
            }
            s.res = res
            s.session = res.optString("sessionId")
            s.title = res.optString("title").ifEmpty { s.url }
            s.avatar = dataUriBitmap(res.optString("avatar"))
            s.saveDir = File(root(), safeDirName(res.optString("title"))).path
            res.optJSONObject("counts")?.let { c -> c.keys().forEach { k -> s.counts[k] = c.optInt(k) } }
            val post = res.optJSONArray("postItems")
            if (post != null && post.length() > 0) {
                val l = mutableStateListOf<TgItem>()
                for (i in 0 until post.length()) TgItem(post.getJSONObject(i)).let {
                    s.byId[it.id] = it
                    l.add(it)
                }
                s.items["post"] = l
                s.scans["post"] = TgScan().also { it.loaded = l.size; it.total = l.size; it.done = true }
                markFiles(s, l)
                l.forEach { if (it.state != TaskStatus.DONE) it.checked = true }
                s.kind = "post"
            } else {
                s.kind = TG_KINDS.firstOrNull { (s.counts[it] ?: 0) > 0 } ?: "video"
            }
            s.state = "list"
            recordParse(s)
            if (s.kind != "post" && (s.counts[s.kind] ?: 0) > 0) scan(s, s.kind, TG_BATCH)
        }
    }

    private fun root() = File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS),
        "${Storage.FOLDER}/Telegram")

    /** 打开成功：记一条解析记录（历史记录页 + 网盘分区里的 Telegram，以后点一下就能重新打开） */
    private fun recordParse(s: TgShare) {
        val res = s.res ?: return
        val info = TG_KINDS.filter { (s.counts[it] ?: 0) > 0 }.joinToString(" · ") { "${TG_KIND_NAMES[it]} ${s.counts[it]}" }
        val post = s.link.optInt("post")
        val pkey = "tg:${res.optLong("peerId")}" + if (post > 0) "/$post" else ""
        val url = if (post > 0) s.url else res.optString("url").ifEmpty { s.url }
        vm.viewModelScope.launch(Dispatchers.IO) {
            runCatching { PyBridge.parseAdd("pan", pkey, s.title, "Telegram", "", url, info, s.counts.values.sum(), 0) }
            vm.afterParseRecorded()
        }
    }

    private fun close(s: TgShare) {
        if (s.req != 0L) PanEngine.cancel(s.req)
        if (s.scanReq != 0L) PanEngine.cancel(s.scanReq)
        s.req = 0
        s.scanReq = 0
        s.scanning = ""
        if (s.session.isNotEmpty()) PanEngine.call("tgClose", JSONObject().put("sessionId", s.session))
        s.session = ""
    }

    fun remove(s: TgShare) {
        close(s)
        shares.remove(s)
    }

    fun clear() = shares.toList().forEach { remove(it) }

    // ---- 扫描
    fun scan(s: TgShare, kind: String, limit: Int) {
        if (s.scanReq != 0L || s.session.isEmpty() || kind == "post") return
        s.scanning = kind
        s.scanNote = ""
        s.scanReq = PanEngine.call("tgScan", JSONObject().put("sessionId", s.session).put("kind", kind)
            .put("limit", maxOf(0, limit))) { r, e ->
            s.scanReq = 0
            s.scanning = ""
            s.scanNote = ""
            if (s !in shares) return@call
            if (e.isNotEmpty()) {
                if (e.expired) { vm.toast("打开太久了，已重新打开"); open(s) }
                else if (!e.cancelled) vm.toast("扫描失败：$e")
                return@call
            }
            val res = r as? JSONObject ?: return@call
            val arr = res.optJSONArray("items") ?: JSONArray()
            val list = s.items.getOrPut(kind) { mutableStateListOf() }
            val have = list.map { it.id }.toHashSet()
            val added = ArrayList<TgItem>()
            for (i in 0 until arr.length()) {
                val o = arr.getJSONObject(i)
                val it = s.byId[o.optString("id")] ?: TgItem(o).also { s.byId[it.id] = it }
                if (have.add(it.id)) added.add(it)
            }
            markFiles(s, added)
            list.addAll(added)
            s.scans.getOrPut(kind) { TgScan() }.apply {
                loaded = res.optInt("loaded")
                total = res.optInt("total")
                done = res.optBoolean("done")
            }
        }
    }

    fun stopScan(s: TgShare) {
        if (s.scanReq != 0L) {
            PanEngine.interrupt(s.scanReq)          // 已经扫到的还会返回
            s.scanNote = "正在停止…"
        }
    }

    fun onScanProgress(p: JSONObject) {
        val s = shares.firstOrNull { it.session.isNotEmpty() && it.session == p.optString("sessionId") } ?: return
        if (p.optString("kind") != s.scanning) return
        val n = p.optInt("loaded")
        val total = p.optInt("total")
        s.scanNote = if (total > 0) "正在扫描 $n / $total" else "正在扫描 $n"
    }

    fun switchKind(s: TgShare, kind: String) {
        if (kind == s.kind) return
        s.kind = kind
        if (kind != "post" && kind !in s.scans && s.scanReq == 0L) scan(s, kind, TG_BATCH)
    }

    fun setAll(s: TgShare, on: Boolean) = s.visible().forEach { if (!on || it.state != TaskStatus.DONE) it.checked = on }

    fun only(s: TgShare, item: TgItem) {
        s.byId.values.forEach { it.checked = false }
        item.checked = true
    }

    /** 保存位置里已经有的文件标成「已下载」 */
    private fun markFiles(s: TgShare, list: List<TgItem>) {
        if (s.saveDir.isEmpty()) return
        val dir = File(s.saveDir)
        val names = runCatching { dir.list()?.toHashSet() }.getOrNull() ?: return
        list.forEach { if (it.name in names && it.state != TaskStatus.QUEUED) it.state = TaskStatus.DONE }
    }

    // ---- 下载
    fun download(s: TgShare, repeat: String = "") {
        if (s.adding || s.state != "list") return
        s.repeatBatch = ""
        val picked = s.picked()
        if (picked.isEmpty()) { vm.toast("还没有勾选要下载的文件"); return }
        val dir = File(s.saveDir.ifEmpty { File(root(), safeDirName(s.title)).path })
        if (!dir.isDirectory && !dir.mkdirs()) {
            vm.toast("没法写入「下载/${Storage.FOLDER}/Telegram」：请在系统设置里允许本应用使用存储空间")
            return
        }
        s.adding = true
        val title = if (picked.size == 1) picked[0].title else "${s.title} · ${picked.size} 个文件"
        val owner = vm.cloud.wantedAccount
        val ids = picked.map { it.id }
        val addedBatch = (app as LinkApplication).transfers.Addition(TG_PROVIDER, title, s.url, dir.path, owner)
        s.req = PanEngine.call("tgDownload", JSONObject().put("sessionId", s.session).put("ids", JSONArray(ids))
            .put("saveDir", dir.path).put("repeatBatch", repeat), save = addedBatch::save) { r, e ->
            s.req = 0
            s.adding = false
            if (e.isNotEmpty()) {
                if (e.expired) { vm.toast("打开太久了，已重新打开，请重新勾选后再点下载"); open(s) }
                else vm.toast("未能确认添加：$e")
                return@call
            }
            val res = r as? JSONObject ?: return@call
            s.repeatBatch = res.optString("duplicate")
            if (s.repeatBatch.isNotEmpty()) return@call
            val added = res.optJSONArray("added") ?: JSONArray()
            val errors = res.optJSONArray("errors")?.length() ?: 0
            if (added.length() == 0) {
                vm.toast("没有加入任何文件" + if (errors > 0) "：${res.getJSONArray("errors").getString(0)}" else "")
                return@call
            }
            val b = addedBatch.batch ?: return@call
            if (b.id !in s.batchIds) s.batchIds.add(b.id)
            picked.forEach { it.checked = false; it.state = TaskStatus.QUEUED }
            vm.toast("✓ 已开始下载 ${b.taskIds.size} 个文件，进度在通知栏" + if (errors > 0) "（$errors 个没加进去）" else "")
            vm.maybeAskBattery()
        }
    }

    /** 系统相册的扫描归进程，这里只更新还开着的卡片。 */
    fun onTasks(fresh: List<String>) {
        val completed = fresh.toHashSet()
        shares.forEach { s -> s.byId.values.forEach {
            if (telegramFileMatches(s.saveDir, it.name, completed)) it.state = TaskStatus.DONE
        } }
    }

    /** 下载页里连同文件删掉了：卡片里不再标「已下载」 */
    fun onFilesDeleted(paths: List<String>) {
        val deleted = paths.filterNot { File(it).exists() }.toSet()
        shares.forEach { s -> s.byId.values.forEach {
            if (telegramFileMatches(s.saveDir, it.name, deleted) && it.state == TaskStatus.DONE) it.state = ""
        } }
    }

    // ---------------------------------------------------------------- 登录
    fun startLogin(after: (() -> Unit)? = null) {
        if (!PanEngine.alive) { vm.toast(PanEngine.error.ifEmpty { "解析组件还没启动好，请稍后再试" }); return }
        afterLogin = after
        refreshStatus { st ->
            val l = TgLogin(if (st.optBoolean("hasApi")) "phone" else "api")
            login = l
        }
    }

    fun setMode(l: TgLogin, mode: String) {
        if (l.busy) return
        PanEngine.call("tgCancelLogin")
        l.mode = mode
        l.stage = ""
        l.status = ""
        l.error = false
        if (mode == "qr") requestQr(l)
    }

    fun requestQr(l: TgLogin) {
        l.stage = ""
        l.qr = null
        l.qrSeq = -1
        l.status = "正在连接 Telegram…"
        l.error = false
        PanEngine.call("tgLoginQR") { r, e ->
            if (login !== l || l.mode != "qr") return@call
            if (e.isNotEmpty() || r !is JSONObject) { l.status = "获取二维码失败：$e"; l.error = true; return@call }
            apply(l, r)
        }
    }

    /** 查一次登录状态（登录窗口每秒调一次） */
    fun poll(l: TgLogin) {
        if (login !== l || l.stage !in setOf("qr", "code", "password")) return
        PanEngine.call("tgLoginState") { r, _ -> if (login === l && r is JSONObject) apply(l, r) }
    }

    fun sendCode(l: TgLogin, phone: String) {
        if (phone.isBlank() || l.busy) return
        l.busy = true
        l.status = "正在发送验证码…"
        l.error = false
        PanEngine.call("tgSendCode", JSONObject().put("phone", phone)) { r, e ->
            l.busy = false
            if (login !== l) return@call
            if (e.isNotEmpty() || r !is JSONObject) { l.status = e.message; l.error = true; return@call }
            apply(l, r)
        }
    }

    fun resendCode(l: TgLogin) {
        PanEngine.call("tgResendCode") { r, e ->
            if (login !== l) return@call
            if (e.isNotEmpty() || r !is JSONObject) { l.status = e.message; l.error = true; return@call }
            apply(l, r)
        }
    }

    fun signIn(l: TgLogin, code: String) {
        if (code.isBlank() || l.busy) return
        l.busy = true
        l.status = "正在登录…"
        l.error = false
        PanEngine.call("tgSignIn", JSONObject().put("code", code)) { r, e ->
            l.busy = false
            if (login !== l) return@call
            if (e.isNotEmpty() || r !is JSONObject) { l.status = e.message; l.error = true; return@call }
            apply(l, r)
        }
    }

    fun password(l: TgLogin, pw: String) {
        if (pw.isEmpty() || l.busy) return
        l.busy = true
        l.status = "正在验证密码…"
        l.error = false
        PanEngine.call("tgPassword", JSONObject().put("password", pw)) { r, e ->
            l.busy = false
            if (login !== l) return@call
            if (e.isNotEmpty() || r !is JSONObject) { l.status = e.message; l.error = true; return@call }
            apply(l, r)
        }
    }

    fun setApi(l: TgLogin, id: String, hash: String, reset: Boolean = false) {
        val p = if (reset) JSONObject().put("apiId", 0).put("apiHash", "")
        else {
            val n = id.trim().toIntOrNull()
            if (n == null) { l.status = "api_id 应该是一串数字"; l.error = true; return }
            JSONObject().put("apiId", n).put("apiHash", hash.trim())
        }
        PanEngine.call("tgSetApi", p) { r, e ->
            if (e.isNotEmpty() || r !is JSONObject) { l.status = e.message; l.error = true; return@call }
            status = r
            if (r.optBoolean("hasApi")) setMode(l, "phone") else { l.status = "还没有可用的 API 凭据"; l.error = true }
        }
    }

    private fun apply(l: TgLogin, st: JSONObject) {
        val stage = st.optString("stage")
        when (stage) {
            "qr" -> {
                if (st.optInt("qrSeq") != l.qrSeq) {
                    l.qrSeq = st.optInt("qrSeq")
                    val bytes = runCatching { Base64.decode(st.optString("qrImage").substringAfter(","), Base64.DEFAULT) }.getOrNull()
                    l.qrPng = bytes
                    l.qr = bytes?.let { BitmapFactory.decodeByteArray(it, 0, it.size)?.asImageBitmap() }
                }
                l.expiresIn = st.optInt("expiresIn")
                l.status = "等待扫码…"
                l.error = false
            }
            "code" -> {
                l.codeVia = st.optString("codeVia")
                l.codeLen = st.optInt("codeLen")
                l.nextVia = st.optString("nextVia")
                if (!l.error) l.status = ""
            }
            "password" -> {
                l.hint = st.optString("hint")
                if (l.stage != "password") { l.status = ""; l.error = false }
            }
            TaskStatus.DONE -> {
                login = null
                val who = st.optJSONObject("user")?.optString("name").orEmpty()
                vm.toast("✓ 已登录 Telegram" + if (who.isNotEmpty()) "：$who" else "")
                refreshStatus()
                shares.filter { it.state == "login" }.forEach { open(it) }
                afterLogin?.invoke()
                afterLogin = null
                return
            }
            "error" -> { l.status = st.optString("error").ifEmpty { "登录失败" }; l.error = true }
        }
        l.stage = stage
    }

    fun cancelLogin() {
        login = null
        afterLogin = null
        PanEngine.call("tgCancelLogin")
    }

    fun logout() {
        PanEngine.call("tgLogout") { _, e ->
            vm.toast(if (e.isNotEmpty()) "退出登录出错：$e" else "已退出 Telegram 登录")
            refreshStatus()
        }
    }

    // ---------------------------------------------------------------- 我的 Telegram 对话
    fun openPicker() {
        if (!PanEngine.alive) { vm.toast(PanEngine.error.ifEmpty { "解析组件还没启动好，请稍后再试" }); return }
        refreshStatus { st ->
            if (!st.optBoolean("loggedIn")) { startLogin { openPicker() }; return@refreshStatus }
            val p = TgPicker()
            picker = p
            PanEngine.call("tgDialogs") { r, e ->
                if (picker !== p) return@call
                val arr = r as? JSONArray
                if (e.isNotEmpty() || arr == null) { p.error = "读取失败：$e"; return@call }
                p.dialogs = List(arr.length()) { arr.getJSONObject(it) }
            }
        }
    }

    fun openPicked(p: TgPicker) {
        val urls = p.checked.toList()
        picker = null
        if (urls.isEmpty()) return
        val links = urls.map { u ->
            val o = JSONObject().put("url", u)
            Regex("https://t\\.me/c/(\\d+)").find(u)?.let { o.put("channel", it.groupValues[1].toLong()) }
                ?: Regex("https://t\\.me/([A-Za-z0-9_]+)").find(u)?.let { o.put("username", it.groupValues[1]) }
            o
        }
        vm.openTelegramLinks(links)
    }
}
