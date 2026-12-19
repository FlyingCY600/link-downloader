package com.videodl.app

import android.app.Application
import android.content.Context
import android.net.Uri
import android.provider.OpenableColumns
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withPermit
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.io.File
import java.util.concurrent.atomic.AtomicLong

class MainViewModel(app: Application) : AndroidViewModel(app) {
    companion object {
        /** 编码偏好里能单独指定的编码（和解析核心 core/quality.py 的 CODEC_PREFS 一致） */
        val CODECS = linkedMapOf("h264" to "H.264", "h265" to "H.265", "av1" to "AV1", "vp9" to "VP9")
        /** 弹幕显示范围：画面高度的百分之几（和电脑版 config.py 的 DANMAKU_AREAS 一致） */
        val DANMAKU_AREAS = linkedMapOf(10 to "10%", 25 to "1/4", 50 to "半屏", 75 to "3/4", 100 to "全屏")
    }

    internal val prefs = app.getSharedPreferences("settings", Context.MODE_PRIVATE)
    val items = mutableStateListOf<VideoItem>()
    val tasks get() = DownloadRepo.tasks

    internal val historyModel = HistoryModel(this)
    val history get() = historyModel.history
    var historySearch by historyModel::historySearch
    var historyMode by historyModel::historyMode
        private set
    var historyKind by historyModel::historyKind
        private set
    var historySection by historyModel::historySection
    var sections by historyModel::sections
        private set
    val parses get() = historyModel.parses
    var counts by historyModel::counts
        private set
    val recent get() = historyModel.recent
    val searchResults get() = historyModel.searchResults
    val searchParses get() = historyModel.searchParses
    var searchQuery by historyModel::searchQuery
    var renaming by historyModel::renaming
    var detailsOf by historyModel::detailsOf
    var moving by historyModel::moving
    var renamingParse by historyModel::renamingParse
    var movingParse by historyModel::movingParse
    var sectionEditor by historyModel::sectionEditor
    fun loadHistory(search: String = historySearch, afterParse: Boolean = false) = historyModel.loadHistory(search, afterParse)
    fun search(q: String) = historyModel.search(q)
    fun afterParseRecorded() = historyModel.afterParseRecorded()
    fun showSection(id: Long) = historyModel.showSection(id)
    fun filterKind(kind: String) = historyModel.filterKind(kind)
    fun showDownloads() = historyModel.showDownloads()
    fun deleteHistory(rec: HistoryRecord) = historyModel.deleteHistory(rec)
    fun clearHistory() = historyModel.clearHistory()
    fun renameRecord(rec: HistoryRecord, title: String) = historyModel.renameRecord(rec, title)
    fun moveRecord(rec: HistoryRecord, sectionId: Long) = historyModel.moveRecord(rec, sectionId)
    fun reparse(url: String) = historyModel.reparse(url)
    fun renameParse(rec: ParseRecord, title: String) = historyModel.renameParse(rec, title)
    fun moveParse(rec: ParseRecord, sectionId: Long) = historyModel.moveParse(rec, sectionId)
    fun deleteParse(rec: ParseRecord) = historyModel.deleteParse(rec)
    fun createSection(name: String, icon: String, moveIn: HistoryRecord? = null, kind: String = "video", moveParse: ParseRecord? = null) = historyModel.createSection(name, icon, moveIn, kind, moveParse)
    fun updateSection(s: Section, name: String, icon: String) = historyModel.updateSection(s, name, icon)
    fun hideSection(s: Section, hidden: Boolean = true) = historyModel.hideSection(s, hidden)
    fun deleteSection(s: Section) = historyModel.deleteSection(s)
    fun uriExists(uri: String): Boolean = historyModel.uriExists(uri)

    var message by mutableStateOf("")
    var ready by mutableStateOf(false)

    internal val loginModel = LoginModel(this)
    var bili by loginModel::bili
    var cookieSites by loginModel::cookieSites
        private set
    var showCookieManager by loginModel::showCookieManager
    var showCookieHelp by loginModel::showCookieHelp
    val loginStates get() = loginModel.loginStates
    var checkingLogins by loginModel::checkingLogins
    var loginNote by loginModel::loginNote
    fun refreshCookies() = loginModel.refreshCookies()
    fun checkLogins(force: Boolean = false) = loginModel.checkLogins(force)
    fun importCookies(uri: Uri) = loginModel.importCookies(uri)
    fun clearCookies(site: CookieSite) = loginModel.clearCookies(site)
    fun onSiteLoggedIn(said: String) = loginModel.onSiteLoggedIn(said)
    fun refreshBili() = loginModel.refreshBili()
    fun refreshBiliIfOffline() = loginModel.refreshBiliIfOffline()
    fun onBiliLoggedIn() = loginModel.onBiliLoggedIn()
    fun logoutBili() = loginModel.logoutBili()

    private var shownSheet by mutableStateOf<EpisodeSheet?>(null)
    var episodeSheet: EpisodeSheet?
        get() = shownSheet
        set(value) {
            value?.let { PyBridge.retain(it.key) }
            shownSheet?.let { it.stopReading(); PyBridge.release(it.key) }
            shownSheet = value
        }
    var loadingEpisodes by mutableStateOf(false)
    var duplicate by mutableStateOf<Pair<VideoItem, HistoryHit>?>(null)
    /** 正在选「只下一段」的视频 */
    var clipItem by mutableStateOf<VideoItem?>(null)

    private val settingsModel = SettingsModel(this)
    var wantSubs by settingsModel::wantSubs
        private set
    var wantCover by settingsModel::wantCover
        private set
    var wantAudioOnly by settingsModel::wantAudioOnly
        private set
    var wantDanmaku by settingsModel::wantDanmaku
    var danmakuFps by settingsModel::danmakuFps
        private set
    var danmakuArea by settingsModel::danmakuArea
        private set
    var danmakuHevc by settingsModel::danmakuHevc
        private set
    var danmakuPreferFps by settingsModel::danmakuPreferFps
        private set
    var bgUnrestricted by settingsModel::bgUnrestricted
        private set
    var askBattery by settingsModel::askBattery
    var themeMode by settingsModel::themeMode
        private set
    var darkOled by settingsModel::darkOled
        private set
    var fontScale by settingsModel::fontScale
        private set
    var sideFontScale by settingsModel::sideFontScale
        private set
    var fontNames by settingsModel::fontNames
        private set
    var nickname by settingsModel::nickname
        private set
    var greeting by settingsModel::greeting
        private set
    var avatar by settingsModel::avatar
        private set
    var avatarEdit by settingsModel::avatarEdit
    var showTips by settingsModel::showTips
        private set
    var codecPref by settingsModel::codecPref
        private set
    var showHdr by settingsModel::showHdr
        private set
    var connections by settingsModel::connections
        private set
    fun changeShowTips(on: Boolean) = settingsModel.changeShowTips(on)
    fun chooseMeteredMode(m: String) = settingsModel.chooseMeteredMode(m)
    fun changeTheme(mode: String) = settingsModel.changeTheme(mode)
    fun changeFontScale(v: Int) = settingsModel.changeFontScale(v)
    fun changeSideFontScale(v: Int) = settingsModel.changeSideFontScale(v)
    fun importFont(kind: String, uri: Uri) = settingsModel.importFont(kind, uri)
    fun resetFont(kind: String) = settingsModel.resetFont(kind)
    fun changeOled(on: Boolean) = settingsModel.changeOled(on)
    fun changeNickname(name: String) = settingsModel.changeNickname(name)
    fun openAvatarImage(uri: Uri) = settingsModel.openAvatarImage(uri)
    fun adjustAvatar() = settingsModel.adjustAvatar()
    fun saveAvatar(result: android.graphics.Bitmap, state: CropState, source: android.graphics.Bitmap?) = settingsModel.saveAvatar(result, state, source)
    fun removeAvatar() = settingsModel.removeAvatar()
    fun refreshGreeting(force: Boolean = false) = settingsModel.refreshGreeting(force)
    val appVersion get() = settingsModel.appVersion
    fun toggleSubs(on: Boolean) = settingsModel.toggleSubs(on)
    fun toggleCover(on: Boolean) = settingsModel.toggleCover(on)
    fun toggleAudioOnly(on: Boolean) = settingsModel.toggleAudioOnly(on)
    var saveLocation by settingsModel::saveLocation
    var saveTreeLabel by settingsModel::saveTreeLabel
    var saveHide by settingsModel::saveHide
    fun refreshSaveLocation() = settingsModel.refreshSaveLocation()
    fun chooseSaveLocation(loc: String) = settingsModel.chooseSaveLocation(loc)
    fun onSaveTreePicked(uri: Uri) = settingsModel.onSaveTreePicked(uri)
    fun toggleSaveHide(on: Boolean) = settingsModel.toggleSaveHide(on)
    fun toggleShowHdr(on: Boolean) = settingsModel.toggleShowHdr(on)
    fun chooseConnections(n: Int) = settingsModel.chooseConnections(n)
    fun chooseCodecPref(pref: String) = settingsModel.chooseCodecPref(pref)
    fun chooseDanmakuFps(fps: Int) = settingsModel.chooseDanmakuFps(fps)
    fun chooseDanmakuArea(area: Int) = settingsModel.chooseDanmakuArea(area)
    fun chooseDanmakuHevc(on: Boolean) = settingsModel.chooseDanmakuHevc(on)
    fun chooseDanmakuPreferFps(on: Boolean) = settingsModel.chooseDanmakuPreferFps(on)
    fun danmakuHint(item: VideoItem): String = settingsModel.danmakuHint(item)
    fun toggleDanmaku(on: Boolean) = settingsModel.toggleDanmaku(on)
    fun refreshBattery() = settingsModel.refreshBattery()
    fun maybeAskBattery() = settingsModel.maybeAskBattery()

    /** 正在查看的弹幕版详情（说明 + 诊断信息） */
    var diagText by mutableStateOf<String?>(null)

    /** 正在预览封面的视频 */
    var coverItem by mutableStateOf<VideoItem?>(null)

    /** 每次提示 +1（同一句话连着出现也能再弹一次） */
    var toastSeq by mutableIntStateOf(0)
        private set

    private val updatesModel = CoreUpdateModel(this)
    var coreInfo by updatesModel::coreInfo
        private set
    var coreBusy by updatesModel::coreBusy
        private set
    var coreProgress by updatesModel::coreProgress
        private set
    var coreStatus by updatesModel::coreStatus
        private set
    var autoCoreUpdate by updatesModel::autoCoreUpdate
        private set
    var coreChannel by updatesModel::coreChannel
        private set
    var coreNew by updatesModel::coreNew
        private set
    var checkAppUpdate by updatesModel::checkAppUpdate
        private set
    var appRelease by updatesModel::appRelease
        private set
    var appCheckBusy by updatesModel::appCheckBusy
        private set
    var appCheckStatus by updatesModel::appCheckStatus
        private set
    var showAppUpdate by updatesModel::showAppUpdate
    var appBannerHidden by updatesModel::appBannerHidden
    fun refreshCore() = updatesModel.refreshCore()
    val corePending get() = updatesModel.corePending
    fun updateCore(manual: Boolean = true) = updatesModel.updateCore(manual)
    fun resetCore() = updatesModel.resetCore()
    fun changeCoreChannel(channel: String) = updatesModel.changeCoreChannel(channel)
    fun updateCoreAndRetry(restart: () -> Unit) = updatesModel.updateCoreAndRetry(restart)
    fun changeAutoCoreUpdate(on: Boolean) = updatesModel.changeAutoCoreUpdate(on)
    val canRestart get() = updatesModel.canRestart
    fun checkApp(manual: Boolean = true) = updatesModel.checkApp(manual)
    fun skipAppVersion() = updatesModel.skipAppVersion()
    fun startUpdate(rel: AppRelease) = updatesModel.startUpdate(rel)
    val appBanner get() = updatesModel.appBanner
    fun changeCheckAppUpdate(on: Boolean) = updatesModel.changeCheckAppUpdate(on)

    private val ids = AtomicLong(1)
    private val notifyUi: (String) -> Unit = ::toast
    val cloud = (app as LinkApplication).cloud              // 谷歌云盘备份
    private val parseSlots = Semaphore(3)
    private val slowSlots = Semaphore(2)        // 抖音单独排队：别的网站不用陪着等

    // 新手帮助（文字在 app/help_guide.py）；第一次装好打开时弹 4 页引导，只出现一次
    var help by mutableStateOf<JSONObject?>(null)
    var showTour by mutableStateOf(false)
    var galleryItem by mutableStateOf<VideoItem?>(null)     // 正在选图片的图文帖
    var showQrScanner by mutableStateOf(false)               // 扫二维码界面
    private val freshInstall = prefs.all.isEmpty()

    fun loadHelp() {
        if (help != null) return
        viewModelScope.launch(Dispatchers.IO) {
            val h = runCatching { PyBridge.helpJson() }.getOrNull()
            withContext(Dispatchers.Main) { if (h != null) help = h }
        }
    }

    /** 正在看帮助里的哪一条（从解析失败的卡片点开的），空 = 没有 */
    var helpTitle by mutableStateOf("")

    fun openTour() { loadHelp(); showTour = true }

    fun finishTour() {
        showTour = false
        prefs.edit().putBoolean("tour_done", true).apply()
    }

    init {
        wantSubs = prefs.getBoolean("want_subs", true)
        wantCover = prefs.getBoolean("want_cover", false)
        wantAudioOnly = prefs.getBoolean("audio_only", false)
        wantDanmaku = prefs.getBoolean("want_danmaku", false)
        danmakuFps = prefs.getInt("danmaku_fps", 60).let { if (it == 120) 120 else 60 }
        danmakuArea = prefs.getInt("danmaku_area", 75).let { if (it in DANMAKU_AREAS) it else 75 }
        danmakuHevc = prefs.getBoolean("danmaku_hevc", false)
        danmakuPreferFps = prefs.getBoolean("danmaku_prefer_fps", false)
        themeMode = prefs.getString("theme", "system") ?: "system"
        darkOled = prefs.getBoolean("dark_oled", false)
        fontScale = prefs.getInt("font_scale", 100)
        sideFontScale = prefs.getInt("side_font_scale", 100)
        fontNames = mapOf("latin" to (prefs.getString("font_latin_name", "") ?: ""), "serif" to (prefs.getString("font_serif_name", "") ?: ""))
        AppFonts.apply(app)
        nickname = prefs.getString("nickname", "") ?: ""
        codecPref = prefs.getString("codec_pref", null)?.takeIf { it == "quality" || it == "best" || it in CODECS } ?: "compat"
        showHdr = prefs.getBoolean("show_hdr", true)
        connections = prefs.getInt("connections", 8).coerceIn(1, 32)
        autoCoreUpdate = prefs.getBoolean("auto_core_update", true)
        coreChannel = if (prefs.getString("core_channel", "stable") == "nightly") "nightly" else "stable"
        showTips = prefs.getBoolean("show_tips", true)
        checkAppUpdate = prefs.getBoolean("check_app_update", true)
        settingsModel.newGreeting()
        DownloadRepo.attach(app)
        DownloadRepo.wantSubs = wantSubs
        DownloadRepo.wantCover = wantCover
        DownloadRepo.wantDanmaku = wantDanmaku
        DownloadRepo.danmakuFps = danmakuFps
        DownloadRepo.danmakuArea = danmakuArea
        DownloadRepo.danmakuHevc = danmakuHevc
        DownloadRepo.danmakuPreferFps = danmakuPreferFps
        refreshBattery()
        cloud.onMessage = notifyUi
        DownloadRepo.onMessage = notifyUi
        DownloadRepo.onDone = { task -> onDownloaded(task) }
        // 流量保护：换到移动数据时暂停下载（设置 → 后台与网站登录 →「用移动数据时」）
        NetGuard.changeMode(prefs.getString("metered_mode", "ask").let { if (it == "continue" || it == "wifi") it else "ask" })
        NetGuard.onMessage = notifyUi
        NetGuard.attach(app)
        AppUpdate.attach(app)
        AppUpdate.onMessage = notifyUi
        AppUpdate.commenting = { commentJob?.running == true }
        appRelease = AppUpdate.release              // 上次下好、还没装的新版本
        viewModelScope.launch(Dispatchers.IO) {
            val a = runCatching { AvatarStore.load(app) }.getOrNull()
            withContext(Dispatchers.Main) { avatar = a }
        }
        viewModelScope.launch(Dispatchers.IO) {
            if (!AppInit.ensure(app).await()) {
                withContext(Dispatchers.Main) {
                    ready = true       // 停止启动动画，等候的操作也要结束
                    toast(AppInit.ERROR)
                }
                return@launch
            }
            android.util.Log.i("VDStart", "python ready ${android.os.SystemClock.elapsedRealtime() -
                android.os.Process.getStartElapsedRealtime()} ms after process start")
            runCatching { PyBridge.setCodecPref(codecPref) }
            runCatching { PyBridge.setShowHdr(showHdr) }
            runCatching { PyBridge.setConnections(connections) }
            DownloadRepo.restore()
            cloud.start()
            withContext(Dispatchers.Main) { ready = true }
            if (freshInstall && !prefs.getBoolean("tour_done", false)) withContext(Dispatchers.Main) { openTour() }
            else if (!prefs.contains("tour_done")) prefs.edit().putBoolean("tour_done", true).apply()   // 从旧版升级：不弹引导
            refreshBili()
            refreshCookies()
            loadHistory()
            refreshCore()
            updatesModel.resumeRetry()
            runCatching { android.util.Log.i("VDStart", "yt-dlp preloaded in ${PyBridge.preload()} s") }   // 第一次解析不用再等加载
            delay(4000)                      // 不和启动时的其他事情抢网络
            if (checkAppUpdate) withContext(Dispatchers.Main) { checkApp(manual = false) }
            if (autoCoreUpdate && updatesModel.onUnmeteredNetwork() &&
                System.currentTimeMillis() - prefs.getLong("core_checked_at", 0) > 20 * 3600_000L) {
                withContext(Dispatchers.Main) { updateCore(manual = false) }
            }
        }
    }

    /** 恢复旧任务还要联网校验内容，继续遵循流量保护。 */
    fun resumeTask(task: DownloadTask) = DownloadRepo.resume(task, byUser = task.parseKey.isNotEmpty())
    fun restartTask(task: DownloadTask) = DownloadRepo.resume(task, restart = true)
    fun pauseTask(task: DownloadTask) = DownloadRepo.pause(task)
    fun pauseVideos() { tasks.toList().forEach { DownloadRepo.pause(it) } }
    fun resumeVideos() {
        // 批量继续不等于用户同意用流量。流量保护仍会在下载实际开始前逐条检查。
        tasks.reversed().filter { it.canResume }.forEach { DownloadRepo.resume(it) }
    }

    override fun onCleared() {
        episodeSheet = null
        clearVideos()
        pan.detach()
        // 新窗口可能先一步接管，旧窗口只能移除自己登记的回调。
        if (DownloadRepo.onMessage === notifyUi) {
            DownloadRepo.onMessage = null
            DownloadRepo.onDone = null
        }
        if (NetGuard.onMessage === notifyUi) NetGuard.onMessage = null
        if (AppUpdate.onMessage === notifyUi) {
            AppUpdate.onMessage = null
            AppUpdate.commenting = { false }
        }
        if (cloud.onMessage === notifyUi) {
            cloud.onMessage = null
            cloud.showGuide = false
        }
        super.onCleared()
    }

    fun toast(text: String) { message = text; toastSeq++ }

    /** 已经弹完了：清掉，不然转屏（界面重建）后又弹一次 */
    fun toastShown(seq: Int) { if (seq == toastSeq) message = "" }

    /** 登录文本只读一次。确认框使用同一份内容，不把文件或网址存入可恢复状态。 */
    fun handleSharedFile(uri: Uri, mime: String? = null) {
        val event = loginModel.newShare()
        viewModelScope.launch(Dispatchers.IO) {
            val resolver = getApplication<Application>().contentResolver
            val type = mime ?: runCatching { resolver.getType(uri) }.getOrNull()
            if (uri.scheme == "content" && type.equals("application/x-bittorrent", ignoreCase = true)) {
                withContext(Dispatchers.Main) {
                    if (loginModel.currentShare(event)) openTorrentFile(uri)
                }
                return@launch
            }
            val text = runCatching {
                require(uri.scheme == "content")
                resolver.openInputStream(uri)!!.use(::readSharedText)
            }.getOrNull()
            val login = text != null && looksLikeLoginFile(text)
            val preview = if (login && awaitReady()) runCatching { PyBridge.cookiesPreview(text!!) }.getOrNull() else null
            withContext(Dispatchers.Main) {
                if (!loginModel.currentShare(event)) return@withContext
                when {
                    text.isNullOrBlank() -> toast("无法读取文件，请选用 4 MB 以内的文本")
                    login -> loginModel.showPreview(text, preview)
                    looksLikeTorrent(text) -> openTorrentFile(uri)
                    else -> submit(text)
                }
            }
        }
    }

    // ------------------------------------------------------------ 二维码（网盘分享海报、截图）

    /** 识别相册里一张图片的二维码（扫码界面「从相册选图片」、相册里「分享 → 识别二维码」） */
    fun scanQrImage(uri: Uri) {
        toast("正在识别图片里的二维码…")
        viewModelScope.launch(Dispatchers.IO) {
            val r = runCatching { QrCodes.fromUri(getApplication(), uri) }
            withContext(Dispatchers.Main) {
                r.onSuccess { onQrTexts(it) }.onFailure {
                    android.util.Log.w("videodl", "识别二维码失败", it)
                    toast("打不开这张图片，换一张试试")
                }
            }
        }
    }

    /** 认出来的二维码：是链接就照常解析（解析时会提示「开始解析 N 个链接」），不是就说明一下 */
    fun onQrTexts(texts: List<String>) {
        val (links, msg) = QrCodes.explain(texts)
        if (links.isNotEmpty()) submit(links) else toast(msg)
    }

    /** 打开种子文件（.torrent）：复制到 App 缓存目录，把路径交给网盘引擎（引擎认「一整行是种子文件路径」） */
    fun openTorrentFile(uri: Uri) {
        viewModelScope.launch(Dispatchers.IO) {
            val app = getApplication<Application>()
            val resolver = app.contentResolver
            var size: Long? = null
            val name = runCatching {
                if (uri.scheme == "file") {
                    size = uri.path?.let { File(it).length() }
                    return@runCatching uri.lastPathSegment
                }
                val columns = arrayOf(OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE)
                resolver.query(uri, columns, null, null, null)?.use {
                    if (!it.moveToFirst()) return@use null
                    val bytes = it.getColumnIndex(OpenableColumns.SIZE)
                    if (bytes >= 0 && !it.isNull(bytes)) size = it.getLong(bytes)
                    val title = it.getColumnIndex(OpenableColumns.DISPLAY_NAME)
                    if (title >= 0) it.getString(title) else null
                }
            }.getOrNull()?.substringBeforeLast('.')?.let { Storage.safeName(it, 60) } ?: "torrent"
            try {
                importTorrent(File(app.cacheDir, "torrents"), name, size, { resolver.openInputStream(uri)!! }, submit = ::submit)
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                withContext(Dispatchers.Main) {
                    toast(if (e is TorrentTooLarge) "种子文件不能超过 $TORRENT_LIMIT_MIB MiB" else "没能读取这个种子文件")
                }
            }
        }
    }

    // ------------------------------------------------------------ 下载直链

    private var directRequest = 0

    fun copyDirect(item: VideoItem, copy: (String) -> Unit) {
        val option = item.options.getOrNull(item.selected)?.takeIf { it.direct } ?: return
        val key = item.key
        val serial = ++directRequest
        toast("正在核对公开直链…")
        viewModelScope.launch {
            val url = withContext(Dispatchers.IO) {
                runCatching { PyBridge.directMedia(key, option.choice) }.getOrDefault("")
            }
            if (serial != directRequest || item !in items || item.state != "ok" ||
                key != item.key || item.options.getOrNull(item.selected) !== option) return@launch
            if (url.isEmpty()) toast("无法确认这个地址能直接下载，未复制")
            else if (runCatching { copy(url) }.isSuccess) toast("已复制当前清晰度的下载直链")
            else toast("复制失败，请重试")
        }
    }

    // ------------------------------------------------------------ 封面

    fun saveCoverNow(item: VideoItem) {
        val key = item.key
        if (!PyBridge.retain(key)) return
        viewModelScope.launch(Dispatchers.IO) {
            val work = java.io.File(getApplication<Application>().cacheDir, "cover_${item.id}")
            val ok = DownloadRepo.saveCover(key, Storage.safeName(item.title), work) != null
            work.deleteRecursively()
            withContext(Dispatchers.Main) {
                toast(if (ok) "✓ 封面已保存到" + Storage.describePictures(getApplication()).let { if (it.startsWith("相册")) it else "「$it」" }
                      else "保存封面失败，请稍后重试")
            }
        }.invokeOnCompletion { PyBridge.release(key) }
    }

    internal suspend fun awaitReady(onError: () -> Unit = {}): Boolean {
        while (!ready) delay(100)
        if (AppInit.ensure(getApplication()).await()) return true
        withContext(Dispatchers.Main) { onError(); toast(AppInit.ERROR) }
        return false
    }

    internal fun bridgeJob(error: String = "历史记录操作失败，请检查手机剩余空间后重试", block: suspend () -> Unit) {
        viewModelScope.launch(Dispatchers.IO) {
            if (!awaitReady()) return@launch
            bridgeResult { block() }.onFailure { withContext(Dispatchers.Main) { toast(error) } }
        }
    }

    // ------------------------------------------------------------ 解析

    /** 从输入框 / 分享过来的文字里提取链接并解析：网盘分享交给网盘引擎，Telegram 频道交给 Telegram 部分（同一个引擎），
     *  其余的交给视频解析。 */
    fun submit(raw: String) = submitInput(raw)

    internal fun submitHistory(urls: List<String>) {
        val unique = urls.distinct()
        submitInput(unique.joinToString("\n"), urls.size, unique.size)
    }

    private fun submitInput(raw: String, selected: Int = 0, unique: Int = 0) {
        bridgeJob("识别链接失败，请重新打开软件后再试") {
            val text = PyBridge.unwrapLinks(raw)
            val urls0 = PyBridge.extractUrls(text)
            val urls = urls0.filter { !PanModel.isPanUrl(it) && !TgModel.isTgUrl(it) }
            val hasPan = PanModel.hasPanLink(text)
            val hasTg = TgModel.hasTgLink(text)
            if (hasPan || hasTg) {
                withContext(Dispatchers.Main) { PanEngine.retryIfNeeded() }
                // 刚打开 App（尤其是刚更新完第一次打开）时引擎可能还在启动：最多等 20 秒
                var waited = 0
                while (!PanEngine.alive && PanEngine.error.isEmpty() && waited++ < 200) delay(100)
            }
            val shares = if (hasPan) PanEngine.detect(text) else emptyList()
            // 引擎还没起来时也先放一张卡片（打不开会显示「重试」），不要把分享过来的链接丢掉
            val tgLinks = if (hasTg) tg.detect(text).ifEmpty { tg.fallbackLinks(urls0) } else emptyList()
            val noLink = if (urls.isEmpty() && shares.isEmpty()) PyBridge.noLinkReason(text).ifEmpty { "没有识别到链接" } else ""
            withContext(Dispatchers.Main) {
                if (urls.isEmpty() && shares.isEmpty() && tgLinks.isEmpty()) {
                    toast(if (selected > 0) "选中 $selected 条，未能识别或解析，请检查链接和解析组件"
                          else missingLinkMessage(hasPan || hasTg, PanEngine.alive, PanEngine.error, noLink))
                    return@withContext
                }
                homeRequest = true
                if (selected > 0) fresh = false     // 历史批量重解析追加到已有结果
                if (fresh) {        // 新的一批：清掉之前的解析结果（下载不受影响）
                    clearVideos()
                    pan.clear()
                    tg.clear()
                    fresh = false
                }
                val batch = ++batchNo          // 一次粘贴的算同一批
                val nv = if (urls.isNotEmpty()) submitUrls(urls, quiet = true, batch = batch) else 0
                val np = pan.addShares(shares, batch) + tg.addLinks(tgLinks, batch)
                val total = urls.size + shares.size + tgLinks.size
                showBatch(batch) { c ->
                    when (c) {
                        is VideoItem -> c.url in urls
                        is PanShare -> shares.any { PanModel.linkKey(it) == c.key }
                        is TgShare -> tgLinks.any { TgModel.linkKey(it) == c.key }
                    }
                }
                toast(if (selected > 0) "选中 $selected 条，开始解析 ${nv + np} 条，重复或已有 ${selected - unique + total - nv - np} 条，未识别 ${(unique - total).coerceAtLeast(0)} 条"
                      else if (nv + np == 0) "这些链接已经在列表里了"
                      else "开始解析 ${nv + np} 个链接" + if (total > nv + np) "（${total - nv - np} 个已在列表中）" else "")
            }
        }
    }

    private var batchNo = 0

    /** 解析结果从上到下：后加的一批在最上面（和电脑版一样），同一批里先 Telegram、再网盘、再视频。
     *  三种各自的列表都是新的在前，所以按批次稳定排序就行 */
    val cards: List<ResultCard> get() = (tg.shares + pan.shares + items).sortedByDescending { it.batch }

    /** 解析结果要滚到哪张卡片，滚完由界面清掉。只在用户加链接时设一次：一次加很多个、登录后自动重新解析时页面不会乱跳 */
    var reveal by mutableStateOf<ResultCard?>(null)

    /** 让界面滚到刚加进来的第一张卡片；一张都没加（都已经在列表里）时滚到已经有的那张 */
    private fun showBatch(batch: Int, already: (ResultCard) -> Boolean) {
        val all = cards
        reveal = all.firstOrNull { it.batch == batch } ?: all.firstOrNull(already)
    }

    /** 返回开始解析的个数：新加的，加上以前没解析成功、这次又粘贴的 */
    fun submitUrls(urls: List<String>, fromCollection: Boolean = false, autoRes: Int? = null, quiet: Boolean = false,
                   batch: Int = ++batchNo, playlets: Map<String, String> = emptyMap()): Int {
        if (fresh && urls.isNotEmpty()) {       // 新的一批：清掉之前的解析结果（下载不受影响）
            clearVideos()
            pan.clear()
            tg.clear()
            fresh = false
        }
        val known = items.map { it.url }.toSet()
        val fresh = urls.filter { it !in known }
        // 上次没解析成功的又粘贴一次（登录好了、开了代理再分享过来）：重新解析，不是只说一句「已经在列表里了」
        val asked = urls.toSet()
        val again = items.filter { it.url in asked && it.state == "error" }
        again.forEach {
            it.autoRes = autoRes
            playlets[it.url]?.let { hint -> it.playlet = hint }
            parse(it)
        }
        // 新解析的放在最上面；一次加入多个时保持原来的先后顺序
        fresh.forEachIndexed { i, url ->
            VideoItem(ids.getAndIncrement(), url, batch).also {
                it.fromCollection = fromCollection
                it.playlet = playlets[url].orEmpty()
                it.autoRes = autoRes
                items.add(i, it)
                parse(it)
            }
        }
        showBatch(batch) { it is VideoItem && it.url in asked }
        val n = submittedUrls(fresh, again.map { it.url })
        if (!quiet) toast(when {
            n == 0 -> "这些链接已经在列表里了"
            autoRes != null -> "已加入 $n 个视频，解析完自动下载"
            else -> "开始解析 $n 个链接"
        })
        return n
    }

    fun parse(item: VideoItem) {
        val generation = ++item.generation
        releaseCard(item)
        item.state = "parsing"
        item.error = ""
        item.errorBody = ""
        item.outdated = false
        item.act = ""
        item.dead = false
        item.note = ""
        viewModelScope.launch(Dispatchers.IO) {
            val slow = runCatching { PyBridge.needsQueue(item.url) }.getOrDefault(false)
            item.waiting = slow
            val r: JSONObject = (if (slow) slowSlots else parseSlots).withPermit {
                if (item !in items) return@launch           // 排队时卡片已经被移除了
                item.waiting = false
                runCatching { PyBridge.parse(item.url, !item.fromCollection, item.playlet) {
                    if (item !in items || generation != item.generation) false else {
                        item.note = it
                        true
                    }
                } }
                    .getOrElse { JSONObject().put("error", it.message ?: "解析出错") }
            }
            try {
                withContext(Dispatchers.Main) {
                    if (item in items && generation == item.generation) applyParse(item, r)
                }
            } finally {
                PyBridge.releaseParsed(r)
            }
        }
    }

    /** 没解析成功的卡片（视频、网盘、Telegram）有几张 */
    val failedCount get() = items.count { it.state == "error" && !it.dead } + pan.shares.count { it.state == "error" } +
        tg.shares.count { it.state == "error" }

    /** 没解析成功的全部重新解析一遍（忘了开 VPN、断网、被网站限制时，不用一张张点） */
    fun retryFailed() {
        items.filter { it.state == "error" && !it.dead }.forEach { parse(it) }
        pan.shares.filter { it.state == "error" }.forEach { pan.open(it) }
        tg.shares.filter { it.state == "error" }.forEach { tg.open(it) }
    }

    private fun applyParse(item: VideoItem, r: JSONObject) {
        if (r.has("videos")) {
            // 一个链接里有好几个视频（一条推文里的几个视频 / 动图等）：和电脑版一样，第一个填进这张卡片，
            // 其余的各一张卡片接在它后面。已经在列表里的（比如这张卡片之后又重新解析）不重复加
            val others = items.filter { it !== item }.map { it.videoKey }.toSet()
            val arr = r.getJSONArray("videos")
            val results = List(arr.length()) { arr.getJSONObject(it) }.filter { it.optString("video_key") !in others }
            val autoRes = item.autoRes
            if (results.isEmpty()) {
                items.remove(item)
                toast("这些视频已经在列表里了")
            } else {
                applyParse(item, results[0])
                var at = items.indexOf(item)
                // 解析期间这张卡片被移除了：其余的也不加
                if (at >= 0) for (extra in results.drop(1)) {
                    val v = VideoItem(ids.getAndIncrement(), item.url, item.batch).also {
                        it.fromCollection = item.fromCollection
                        it.autoRes = autoRes
                    }
                    items.add(++at, v)
                    applyParse(v, extra)
                }
                if (results.size > 1 && at >= 0) toast("这个链接里有 ${results.size} 个视频")
            }
            // 同时还有只给了地址、要再解析的（很少见）：照旧弹出选集
            r.optJSONObject("playlist")?.let { episodeSheet = sheetOf(it) }
            return
        }
        if (r.has("playlist")) {
            // 粘贴的是 B站 主页 / 收藏夹 / 播放列表：卡片留着当「列表卡片」（点「选择视频」随时再打开选集），
            // 先弹出选集。Python 那边记了一条解析记录（历史记录里点一下就能重新打开）
            val p = r.getJSONObject("playlist")
            item.sheet = p
            item.key = p.optString("key")
            PyBridge.retain(item.key)
            item.title = p.optString("title").ifEmpty { item.url }
            item.platform = p.optString("platform")
            item.uploader = p.optString("uploader").takeIf { it != item.title } ?: ""
            item.listLabel = p.optString("label").ifEmpty { p.optString("kind", "播放列表") }
            item.listInfo = p.optString("summary")
            item.state = "list"
            episodeSheet = sheetOf(p)
            afterParseRecorded()
            return
        }
        if (r.has("error")) {
            // 卡片上是给用户看的说法，网站原来的报错写进日志（只在手机本地），出问题时好查
            android.util.Log.w("videodl", "解析失败：${r.optString("raw").ifEmpty { r.optString("error") }}\n${r.optString("log")}")
            item.outdated = r.optBoolean("outdated")
            item.act = r.optString("act")
            item.loginSite = r.optString("site")
            item.dead = r.optBoolean("dead")
            item.errorBody = r.optString("body")
            item.help = r.optString("help")
            item.latestError = r.optString("latest_error")
            item.error = if (updatesModel.coreUpToDate && coreNew.isEmpty() && item.latestError.isNotEmpty()) item.latestError
                         else r.getString("error")
            item.state = "error"
            if (item.outdated) updatesModel.checkCoreOnFailure()
            return
        }
        item.key = r.getString("key")
        PyBridge.retain(item.key)
        item.videoKey = r.getString("video_key")
        item.title = r.getString("title")
        item.platform = r.optString("platform")
        item.uploader = r.optString("uploader")
        item.duration = r.optDouble("duration", 0.0)
        item.thumbnail = r.optString("thumbnail")
        item.locked = r.optString("locked")
        item.options = qualityOptions(r)

        item.danmaku = r.optBoolean("danmaku")
        item.gallery = r.optString("gallery")
        item.images = galleryImages(r)

        item.pick = null
        item.commentCount = r.optInt("comment_count")
        item.subs = subtitleNames(r)
        item.history = historyHits(r).filter { uriExists(it.uri) }

        item.collection = collectionInfo(r)

        item.selected = if (wantAudioOnly) pickAudio(item.options) else 0
        item.state = "ok"
        afterParseRecorded()        // 解析成功会记一条解析记录（Python 那边记的），刷新历史记录
        item.autoRes?.let { res ->
            item.autoRes = null
            item.selected = pickByRes(item.options, res)
            if (item.history.none { it.quality == effectiveTag(item) }) startDownload(item)
        }
    }

    private fun releaseCard(item: VideoItem) {
        PyBridge.release(item.key)
        item.key = ""
        item.sheet = null
    }

    private fun clearVideos() {
        items.forEach { releaseCard(it) }
        items.clear()
    }

    fun remove(item: VideoItem) {
        if (items.remove(item)) releaseCard(item)
        if (items.isEmpty() && pan.shares.isEmpty() && tg.shares.isEmpty()) { fresh = false; refreshGreeting(force = true) }
    }

    fun clearItems() {
        clearVideos()
        pan.clear()
        tg.clear()
        fresh = false
        refreshGreeting(force = true)
    }

    /** 点了「解析新链接」：回到首页（问候语）。之前的结果先留着，首页上可以点回去；在首页解析新链接时才清掉。 */
    var fresh by mutableStateOf(false)
        private set

    fun newSession() {
        if (items.isNotEmpty() || pan.shares.isNotEmpty() || tg.shares.isNotEmpty()) fresh = true
        refreshGreeting(force = true)
    }

    fun backToResults() { fresh = false }

    // ------------------------------------------------------------ 合集 / 选集

    /** 列表卡片的「选择视频」：再打开一次选集 */
    fun openList(item: VideoItem) {
        item.sheet?.let { episodeSheet = sheetOf(it) }
    }

    fun openCollection(item: VideoItem) {
        if (loadingEpisodes) return
        val key = item.key
        if (!PyBridge.retain(key)) return
        loadingEpisodes = true
        if (item.collection?.count == -1) toast("正在获取视频列表…")
        viewModelScope.launch(Dispatchers.IO) {
            val r = runCatching { PyBridge.collectionEntries(key) }.getOrElse { JSONObject().put("error", it.message) }
            withContext(Dispatchers.Main) {
                loadingEpisodes = false
                if (r.has("error")) toast("获取列表失败：${r.optString("error")}") else episodeSheet = sheetOf(r)
            }
        }.invokeOnCompletion { PyBridge.release(key) }
    }

    /** 选集面板里换来源（B站 主页的投稿 / 合集 / 收藏夹，我的收藏夹里的各个收藏夹） */
    fun switchSource(sheet: EpisodeSheet, key: String) {
        if (sheet.switching || key == sheet.source || sheet.key.isEmpty()) return
        sheet.stopReading()
        sheet.postMessage = ""
        if (key.startsWith("up:") && sheet.posts != null) {
            sheet.episodes = sheet.postRows
            sheet.source = key
            return
        }
        sheet.switching = true
        viewModelScope.launch(Dispatchers.IO) {
            val r = runCatching { PyBridge.collectionSwitch(sheet.key, key) }.getOrElse { JSONObject().put("error", it.message) }
            withContext(Dispatchers.Main) {
                if (episodeSheet !== sheet) return@withContext
                sheet.switching = false
                if (r.has("error")) { toast("读取列表失败：${r.optString("error")}"); return@withContext }
                sheet.episodes = episodesOf(r.optJSONArray("entries") ?: org.json.JSONArray())
                sheet.source = key
            }
        }
    }

    /** 一次只读一页。离开选集、换来源或停止后，正在返回的这一页不再写入。 */
    fun readPosts(sheet: EpisodeSheet, all: Boolean) {
        if (episodeSheet !== sheet || sheet.reader != null || sheet.switching || !sheet.source.startsWith("up:")) return
        val source = sheet.source
        sheet.postMessage = ""
        val job = viewModelScope.launch(start = kotlinx.coroutines.CoroutineStart.LAZY) {
            try {
                do {
                    val cursor = sheet.posts ?: break
                    if (cursor.optInt("next") <= 0) break
                    val rows = sheet.episodes
                    val (result, more) = withContext(Dispatchers.IO) {
                        val r = PyBridge.collectionMore(sheet.key, source, cursor.toString(), rows.joinToString("\n") { it.url })
                        r to (r.optJSONArray("entries")?.let { episodesOf(it, rows.size) } ?: emptyList())
                    }
                    if (episodeSheet !== sheet || sheet.source != source) break
                    if (result.has("error")) {
                        sheet.postMessage = result.optString("error")
                        break
                    }
                    val state = result.getJSONObject("posts")
                    sheet.episodes = rows + more
                    sheet.postRows = sheet.episodes
                    sheet.posts = state
                    // 从卡片再次打开选集时也用已读页。只更新同一次解析的卡片。
                    items.firstOrNull { it.key == sheet.key }?.let { card ->
                        val added = result.getJSONArray("entries")
                        card.sheet?.let { page ->
                            val entries = page.getJSONArray("entries")
                            for (i in 0 until added.length()) entries.put(added.getJSONObject(i))
                            page.put("posts", state)
                        }
                        val total = state.optInt("total")
                        card.listInfo = "投稿已读 ${sheet.episodes.size}" + (if (total > 0) " / $total" else "") + " 个"
                    }
                    if (!all || state.optInt("next") == 0) break
                    delay(500)
                } while (true)
            } catch (e: kotlinx.coroutines.CancellationException) {
                throw e
            } catch (_: Exception) {
                sheet.postMessage = "读取失败，请重试"
            } finally {
                if (sheet.reader === coroutineContext[kotlinx.coroutines.Job]) sheet.reader = null
            }
        }
        sheet.reader = job
        job.start()
    }

    /** 我的 B站 收藏夹：自己的全部收藏夹（含私密）、收藏的合集、稍后再看 */
    fun openBiliFavorites() {
        if (loadingEpisodes) return
        loadingEpisodes = true
        toast("正在读取 B站 收藏夹…")
        viewModelScope.launch(Dispatchers.IO) {
            if (!awaitReady { loadingEpisodes = false }) return@launch
            val r = runCatching { PyBridge.biliFavorites() }.getOrElse { JSONObject().put("error", it.message) }
            try {
                withContext(Dispatchers.Main) {
                    loadingEpisodes = false
                    val p = r.optJSONObject("playlist")
                    if (p == null) toast("读取收藏夹失败：${r.optString("error")}") else episodeSheet = sheetOf(p)
                }
            } finally {
                PyBridge.releaseParsed(r)
            }
        }
    }

    fun addEpisodes(selected: List<Episode>, autoDownload: Boolean, res: Int) {
        episodeSheet = null
        submitUrls(selected.map { it.url }, fromCollection = true, autoRes = if (autoDownload) res else null,
            playlets = selected.filter { it.playlet.isNotEmpty() }.associate { it.url to it.playlet })
    }

    // ------------------------------------------------------------ 下载

    fun download(item: VideoItem) {
        if (item.state != "ok") return
        val tag = effectiveTag(item)
        // 下载过：先问一下（图文只选了几张时不问：用户就是要补下这几张）
        val hit = if (item.pick != null && item.gallery.isNotEmpty()) null else item.history.firstOrNull { it.quality == tag }
        if (hit != null) { duplicate = item to hit; return }
        if (!startDownload(item)) { toast("未重复添加，请查看下载列表"); return }
        toast(if (DownloadRepo.willBurn(item, item.selected)) "✓ 已加入下载，下载完会生成弹幕版，进度在通知栏"
              else "✓ 已加入下载，可以切到别的 App，进度在通知栏")
        maybeAskBattery()
    }

    /** 只下载 [from, to) 秒这一段 */
    fun downloadClip(item: VideoItem, from: Double, to: Double) {
        item.clip = from to to
        if (!DownloadRepo.enqueue(item, item.selected, from to to)) { toast("未重复添加，请查看下载列表"); return }
        toast("✓ 已加入下载：${Clip.clock(from)} ～ ${Clip.clock(to)}")
        maybeAskBattery()
    }

    /** 全部下载：按每张卡片选好的清晰度，跳过已经在下载或下载过的 */
    fun downloadAll() {
        var n = 0
        var skipped = 0
        // 网盘分享：还没下载过、不用先登录的，按勾选的文件下载
        pan.shares.filter { it.state == "list" && it.note.isEmpty() && it.batchIds.isEmpty() && !it.adding && pan.picked(it).isNotEmpty() }
            .forEach { pan.download(it); n++ }
        // Telegram 频道：按勾选的文件下载（已经点过下载的不重复）
        tg.shares.filter { it.state == "list" && it.batchIds.isEmpty() && !it.adding && it.picked().isNotEmpty() }
            .forEach { tg.download(it); n++ }
        items.filter { it.state == "ok" }.forEach { item ->
            val busy = tasks.any { it.card === item.identity && it.option.choice == item.options[item.selected].choice && it.section == null && (it.active || it.status == TaskStatus.DONE) }
            when {
                busy -> {}
                item.history.any { it.quality == effectiveTag(item) } -> skipped++
                else -> if (startDownload(item)) n++
            }
        }
        toast(when {
            n > 0 -> "✓ 已加入 $n 个下载" + if (skipped > 0) "，跳过 $skipped 个下载过的" else ""
            skipped > 0 -> "这 $skipped 个视频都下载过了（单独点「下载」可以重新下载）"
            else -> "没有可下载的视频"
        })
        if (n > 0) maybeAskBattery()
    }

    /** 历史记录里的清晰度：弹幕版带后缀，和原视频分开判断「下载过没有」 */
    fun effectiveTag(item: VideoItem): String =
        item.options[item.selected].tag + if (DownloadRepo.willBurn(item, item.selected)) DownloadTask.DANMAKU_SUFFIX else ""

    fun startDownload(item: VideoItem) = DownloadRepo.enqueue(item, item.selected)

    fun retry(task: DownloadTask) = DownloadRepo.retry(task)
    fun cancel(task: DownloadTask) = DownloadRepo.cancel(task)
    fun removeTask(task: DownloadTask) = DownloadRepo.remove(task)

    private fun onDownloaded(task: DownloadTask) {
        val uri = task.savedUri?.toString() ?: return
        val q = showTag(task.savedTag) + if (task.burned) DownloadTask.DANMAKU_SUFFIX else ""
        // 第一次下到字幕：说一下怎么显示，以后不再提（每次都提醒会烦人）
        if (task.subCount > 0 && !prefs.getBoolean("sub_hint_shown", false)) {
            prefs.edit().putBoolean("sub_hint_shown", true).apply()
            task.subHint = true
        }
        items.filter {
            if (task.videoKey.isNotEmpty()) it.videoKey == task.videoKey
            else task.source.isNotEmpty() && VideoJob.source(it.videoKey, task.option.choice) == task.source
        }.forEach { item ->
            item.history = listOf(HistoryHit(q, uri, System.currentTimeMillis() / 1000.0)) + item.history.filter { it.quality != q }
        }
        loadHistory()
    }

    /** 网盘分享、网盘下载、网盘账号（引擎在这里启动） */
    val pan = PanModel(this, app)
    val tg = TgModel(this, app)            // Telegram 频道 / 群组（和网盘共用引擎）
    init { pan.reconnect() }

    /** 让界面回到首页（停在别的页面时从别的 App 分享链接过来、从设置里选好「我的 Telegram 对话」之后）。界面切过去后改回 false */
    var homeRequest by mutableStateOf(false)
    /** 打开本 App 的那个分享已经处理过了 */
    var shareTaken = false

    /** 从「我的 Telegram 对话」里选的：放进首页（和粘贴链接一样） */
    fun openTelegramLinks(links: List<org.json.JSONObject>) {
        if (fresh) {
            clearVideos()
            pan.clear()
            tg.clear()
            fresh = false
        }
        val batch = ++batchNo
        val n = tg.addLinks(links, batch)
        showBatch(batch) { c -> c is TgShare && links.any { TgModel.linkKey(it) == c.key } }
        homeRequest = true
        if (n == 0) toast("已经在解析列表里了")
    }

    private val commentModel = CommentModel(this)
    var commentOpts by commentModel::commentOpts
        private set
    var commentJob by commentModel::commentJob
        private set
    var ytApiKey by commentModel::ytApiKey
        private set
    fun changeYtApiKey(key: String) = commentModel.changeYtApiKey(key)
    fun openComments(url: String, title: String, count: Int = 0) = commentModel.openComments(url, title, count)
    fun closeComments() = commentModel.closeComments()
    fun stopComments(job: CommentJob) = commentModel.stopComments(job)
    fun startComments(job: CommentJob, opts: CommentOpts) = commentModel.startComments(job, opts)

}
