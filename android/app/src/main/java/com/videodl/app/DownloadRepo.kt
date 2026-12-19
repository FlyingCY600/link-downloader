package com.videodl.app

import android.app.Application
import android.net.Uri
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext
import java.io.File
import java.util.concurrent.atomic.AtomicLong

/**
 * [burn]：生成弹幕版（只保留弹幕版）；[saveCover]：同时把封面存到相册。都在加入下载时按当时的开关决定。
 * [section]：只下载这一段（开始秒、结束秒）。
 */
class DownloadTask(val id: Long, item: VideoItem, optIndex: Int, val burn: Boolean, val saveCover: Boolean,
                   val section: Pair<Double, Double>? = null) {
    // 原卡片关掉、重新解析、登录解锁清晰度，都不改变已加入的任务。
    val card = item.identity
    @Volatile var parseKey = item.key
        internal set
    val videoKey = item.videoKey
    @Volatile var option = item.options[optIndex]
        internal set
    internal var source = VideoJob.source(videoKey, option.choice)
    internal var job: VideoJob? = null // 仅由后台存盘队列更新
    internal var lastProgressSave = 0L
    internal var historyId = 0L
    internal var needsRestart by mutableStateOf(false)
    internal var restartApproved = false
    internal var unsupported = false
    internal val canResume get() = status == TaskStatus.PAUSED && !unsupported && !needsRestart
    val platform = item.platform
    val thumbnail = item.thumbnail
    val duration = item.duration
    var imageCount = item.images.size
        internal set
    val tag = option.tag + (section?.let { " · 片段 ${Clip.clock(it.first)}～${Clip.clock(it.second)}" } ?: "")
    var savedTag = tag                              // 实际下载的格式（自动换格式重试时会变）
    val title = item.title
    // queued / running / merging / converting / burning / saving / finishing / done / failed / cancelled / paused
    // finishing：主文件已存好，允许跳过剩余附件，不能取消已发布的文件或历史登记。
    // paused：用户暂停或流量保护暂停。已经下载的内容保留，继续时接着下。
    var status by mutableStateOf(TaskStatus.QUEUED)
    /** 是流量保护（NetGuard）暂停的：连回 Wi-Fi 自动继续 */
    var heldByNet by mutableStateOf(false)
    internal var waitingForNetwork by mutableStateOf(false)
    /** 用户在移动数据下自己点了「继续」：流量保护不再拦它 */
    @Volatile var exemptNet = false
    /** 正在暂停：下载停下来以后记成 paused（而不是 cancelled），临时文件夹留着 */
    var pausing by mutableStateOf(false)
    var progress by mutableStateOf(0f)
    var done by mutableStateOf(0L)
    var total by mutableStateOf(section?.takeIf { item.duration > 0 }?.let { (a, b) -> (option.size * (b - a) / item.duration).toLong() }
        ?: option.size)
    var speed by mutableStateOf(0L)
    var stage by mutableStateOf("")
    // 合并、转换干到哪了（0 到 1，还不知道是 0）、大约还要几秒（估不出来是 -1）
    var postProgress by mutableStateOf(0f)
    var postLeft by mutableStateOf(-1)
    var error by mutableStateOf("")
    var note by mutableStateOf("")                  // 完成时的补充说明（如弹幕版失败改存原视频）
    var savedUri by mutableStateOf<Uri?>(null)
    var outputs: List<SavedOutput> = emptyList()
    internal val gallery = GalleryProgress { isCancelled }
    var mime = "video/mp4"
    var subCount by mutableStateOf(0)
    /** 第一次下到字幕：在这个任务下面说明怎么显示（只出现这一次） */
    var subHint by mutableStateOf(false)
    var coverSaved by mutableStateOf(false)
    val cloudGroup = "task:${java.util.UUID.randomUUID()}"
    internal fun deliver(upload: (DownloadTask) -> Unit, screen: ((DownloadTask) -> Unit)?) {
        // 备份由下载进程接手，页面可能已划掉。
        if (cloud) upload(this)
        screen?.invoke(this)
    }
    var cloudAccount = ""
    val cloud get() = cloudAccount.isNotEmpty()
    var burned by mutableStateOf(false)
    var diag by mutableStateOf("")                  // 弹幕版的诊断信息（源视频参数、编码器能力），任务卡片上可以查看
    @Volatile var callback: DownloadCallback? = null
        private set

    // 以下队列操作只在主线程做。等位置、正在下和清理文件共用一个执行者。
    private var scheduled = false

    internal fun schedule(): Boolean {
        if (scheduled || status != TaskStatus.QUEUED) return false
        scheduled = true
        return true
    }

    internal fun claimVideo(known: Boolean, guard: Boolean, blocked: Boolean, cb: DownloadCallback): Boolean {
        if (!scheduled || status != TaskStatus.QUEUED || callback != null) return false
        waitingForNetwork = parseKey.isEmpty() && !known && guard && !exemptNet
        if (waitingForNetwork) {
            heldByNet = false
            status = TaskStatus.PAUSED
            return false
        }
        return claim(blocked, cb)
    }

    internal fun retryWhenKnown(blocked: Boolean) = status == TaskStatus.PAUSED &&
        (waitingForNetwork || heldByNet && !blocked)

    internal fun claim(blocked: Boolean, cb: DownloadCallback): Boolean {
        if (!scheduled || status != TaskStatus.QUEUED || callback != null) return false
        if (blocked && !exemptNet) {
            status = TaskStatus.PAUSED
            heldByNet = true
            return false
        }
        pausing = false
        callback = cb
        status = TaskStatus.RUNNING
        return true
    }

    internal fun accepts(cb: DownloadCallback) = callback === cb && !cb.cancelled && status == TaskStatus.RUNNING

    internal fun stopped() {
        cancelling = false
        canSkipExtras = false
        callback = null
        scheduled = false
    }

    var canSkipExtras by mutableStateOf(false)
        private set

    internal fun beginFinishing(extras: Boolean) {
        status = TaskStatus.FINISHING
        cancelling = false
        speed = 0
        progress = 1f
        canSkipExtras = extras && !isCancelled
    }

    internal fun skipExtras() {
        if (!canSkipExtras) return
        canSkipExtras = false
        callback?.cancelled = true
    }

    internal fun allowExtraWrite(tree: Boolean, blocked: Boolean): Boolean =
        !isCancelled && (!tree || !blocked || exemptNet)

    internal fun finishExtras(missing: Boolean, blocked: Boolean = false) {
        canSkipExtras = false
        if (missing) {
            val message = when {
                blocked -> "流量保护已跳过部分附件，主文件已保留"
                isCancelled -> "已跳过剩余附件，主文件已保留"
                else -> "部分附件未保存，主文件已保留"
            }
            note = listOf(note, message).filter { it.isNotEmpty() }.joinToString("；")
        }
    }
    /** 图文帖：只下这几张（第几张，从 1 起）；null = 全部 */
    var pick: List<Int>? = null
    /** 存到哪了（给用户看，如「「下载/链接解析下载器」」）：存的时候记下，之后改了保存位置也不变 */
    var savedWhere by mutableStateOf("")
    val active get() = status in ACTIVE
    val clearable get() = status == TaskStatus.DONE || status == TaskStatus.CANCELLED
    val pausable get() = !cancelling && !pausing && (status == TaskStatus.QUEUED || status == TaskStatus.RUNNING)
    var cancelling by mutableStateOf(false)
        internal set
    val cancellable get() = status in ACTIVE && status != TaskStatus.FINISHING && !cancelling
    val isCancelled get() = callback?.cancelled == true

    companion object {
        val ACTIVE = setOf(TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.MERGING, TaskStatus.CONVERTING, TaskStatus.BURNING, TaskStatus.SAVING, TaskStatus.FINISHING)
        const val DANMAKU_SUFFIX = " 弹幕版"      // 历史记录里的清晰度后缀，用来区分原视频和弹幕版
    }
}

/**
 * 下载队列：独立于界面存在（界面关掉、切到后台也继续），由 DownloadService 保持前台运行并在通知栏显示进度。
 * 所有 Compose 状态只在主线程修改。
 */
object DownloadRepo {
    val tasks = mutableStateListOf<DownloadTask>()
    var onMessage: ((String) -> Unit)? = null
    /** 下载完成：界面据此刷新「已下载」标记、历史记录。 */
    var onDone: ((DownloadTask) -> Unit)? = null
    /** 界面上的开关（加入下载时读取） */
    @Volatile var wantSubs = true
    @Volatile var wantCover = false
    @Volatile var cloudAccount = ""          // 加入下载时决定是否上传、传到哪个账号
    @Volatile var wantDanmaku = false
    @Volatile var danmakuFps = 60            // 弹幕版里弹幕的帧率：60 / 120（画面保持原来的帧率）
    @Volatile var danmakuArea = 75           // 弹幕显示范围：画面高度的百分之几
    @Volatile var danmakuHevc = false        // 手机的 H.264 编码器跑不了时，允许弹幕版改用 H.265
    @Volatile var danmakuPreferFps = false   // 分辨率和 120 帧不能兼得时：保持 120 帧（降低分辨率）；否则保持分辨率（降为 60 帧）

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val slots = VideoSlots(2)
    // 弹幕版一次只生成一个：硬件编码器同时开两路 4K 高帧率很容易超出手机的能力（第二路直接失败，退回原帧率）
    private val burnLock = Mutex()
    private val ids = AtomicLong(1)
    private lateinit var app: Application

    private val disk = Dispatchers.IO.limitedParallelism(1)
    private lateinit var jobs: VideoJobs
    private val restoreLock = Mutex()
    private var restored = false

    fun attach(ctx: Application) {
        app = ctx
        if (!::jobs.isInitialized) jobs = VideoJobs(app.noBackupFilesDir)
    }

    /** 只加载本地队列。未完成的任务等用户手动继续，已完成的只展示仍存在的下载记录。 */
    suspend fun restore() = restoreLock.withLock {
        if (restored) return@withLock
        val rows = withContext(disk) {
            jobs.load().mapNotNull { row ->
                runCatching {
                    if (row.history == 0L) return@runCatching row.pausedTask(ids.getAndIncrement())
                    val record = PyBridge.historyItem(row.history)
                    if (record == null || record.optLong("id") != row.history) {
                        jobs.forget(row)
                        return@runCatching null
                    }
                    val uri = Uri.parse(record.getString("filepath"))
                    if (uri.scheme !in setOf("content", "file")) return@runCatching null
                    val id = ids.getAndIncrement()
                    val item = VideoItem(id, "", 0).apply {
                        title = record.optString("title")
                        platform = record.optString("platform")
                        options = listOf(QualityOpt("", showTag(record.optString("quality")), "video", record.optLong("size"), 0, 0))
                    }
                    DownloadTask(id, item, 0, false, false).apply {
                        job = row
                        historyId = row.history
                        mime = row.mime
                        savedUri = uri
                        done = total
                        progress = 1f
                        status = TaskStatus.DONE
                    }
                }.getOrNull()
            }
        }
        withContext(Dispatchers.Main) {
            tasks.addAll(rows)
            restored = true
        }
        // 每个进程只清一次，和读写任务记录排在同一个队列里。还在列表里的任务引用的目录不动。
        scope.launch(disk) { runCatching { jobs.sweep() } }
        scope.launch { runCatching { clearLegacyVideoCache(app.cacheDir) } }
    }

    val activeTasks get() = tasks.filter { it.active }

    /** 这个选项下载时会不会生成弹幕版 */
    fun willBurn(item: VideoItem, index: Int) =
        wantDanmaku && item.danmaku && item.options.getOrNull(index)?.kind == "video"

    fun enqueue(item: VideoItem, index: Int, section: Pair<Double, Double>? = null): Boolean {
        val task = DownloadTask(ids.getAndIncrement(), item, index, willBurn(item, index), wantCover, section)
        if (item.options.getOrNull(index)?.kind == "gallery") task.pick = item.pick?.sorted()
        if (tasks.any { it.duplicates(task) } || !PyBridge.retain(task.parseKey)) return false
        task.cloudAccount = cloudAccount
        val initial = task.newJob()
        scope.launch(disk) {
            val token = runCatching { PyBridge.videoResumeToken(task.parseKey, task.option.choice) }.getOrDefault("")
            task.job = initial.copy(token = token)
            runCatching { jobs.write(task.job!!) }
        }
        tasks.add(0, task)
        start(task)
        return true
    }

    fun retry(task: DownloadTask) {
        if (task !in tasks || task.status !in setOf(TaskStatus.FAILED, TaskStatus.CANCELLED)) return
        if (task.needsRestart) {
            task.status = TaskStatus.PAUSED
            return
        }
        if (tasks.any { it !== task && it.duplicates(task) }) {
            onMessage?.invoke("相同任务已在下载列表中")
            return
        }
        task.status = TaskStatus.QUEUED; task.error = ""; task.note = ""; task.stage = ""; task.progress = 0f; task.done = 0; task.speed = 0
        start(task)
    }

    fun cancel(task: DownloadTask) {
        if (task.status == TaskStatus.FINISHING) {
            task.skipExtras()
            return
        }
        task.pausing = false
        task.heldByNet = false
        if (task.active && task.status != TaskStatus.QUEUED)
            task.cancelling = true
        task.callback?.cancelled = true
        if (task.status == TaskStatus.QUEUED || task.status == TaskStatus.PAUSED) {
            task.status = TaskStatus.CANCELLED
            checkpoint(task, clear = true)
        }
    }

    fun remove(task: DownloadTask) {
        if (task.active || !tasks.remove(task)) return
        checkpoint(task, clear = true, remove = true)
        if (task.status != TaskStatus.DONE) PyBridge.release(task.parseKey)
    }

    fun historyRemoved(id: Long? = null) {
        tasks.filter { it.status == TaskStatus.DONE && (id == null || it.historyId == id) }.forEach { remove(it) }
    }

    /**
     * 暂停：正在下的停下来，已经下的留在工作目录里，继续时接着下（Python 那边的 .part + .vdstate）。
     * 排队的直接标成暂停。合并、保存这些不用网络的步骤不打断。返回是否暂停了。
     */
    fun pause(task: DownloadTask, byNet: Boolean = false): Boolean {
        if (!task.pausable || byNet && task.exemptNet) return false
        when (task.status) {
            TaskStatus.QUEUED -> { task.status = TaskStatus.PAUSED; task.heldByNet = byNet }
            TaskStatus.RUNNING -> { task.heldByNet = byNet; task.pausing = true; task.callback?.cancelled = true }
            else -> return false
        }
        return true
    }

    /**
     * 继续暂停的任务。[byUser]：用户自己点的。任务是流量保护暂停的（卡片写着等 Wi-Fi），点继续就是同意用流量，不再拦它。
     * 自己暂停的任务换到移动数据后再点继续，和新加的下载一样先按「用移动数据时」的设置询问或等 Wi-Fi。
     */
    fun resume(task: DownloadTask, byUser: Boolean = false, restart: Boolean = false) {
        if (task.status != TaskStatus.PAUSED || task.unsupported || task.needsRestart && !restart && !task.restartApproved) return
        if (tasks.any { it !== task && it.duplicates(task) }) return
        if (restart) task.restartApproved = true
        if (byUser && task.heldByNet && NetGuard.blocked) task.exemptNet = true
        task.waitingForNetwork = false
        task.heldByNet = false
        task.pausing = false
        task.status = TaskStatus.QUEUED
        task.error = ""
        start(task)
    }

    private fun checkpoint(task: DownloadTask, clear: Boolean = false, remove: Boolean = false): kotlinx.coroutines.Job {
        val status = task.status
        val bytes = task.done
        val total = task.total
        val historyId = task.historyId
        val mime = task.mime
        val review = task.needsRestart
        return scope.launch(disk) {
            val before = task.job ?: return@launch
            var row = before.copy(done = bytes, total = total, state = if (review) VideoJob.REVIEW else status)
            if (clear) {
                val cleared = runCatching { jobs.clearWork(before) }.getOrDefault(false)
                if (!cleared) scope.launch(Dispatchers.Main) {
                    onMessage?.invoke("部分下载缓存无法核实或清理，已保留。")
                }
                row = row.withoutWork()
            }
            if (status == TaskStatus.DONE) row = row.copy(history = historyId, mime = mime)
            task.job = if (remove) null else row
            runCatching {
                if (remove || status == TaskStatus.CANCELLED || status == TaskStatus.DONE && historyId <= 0)
                    jobs.forget(row)
                else jobs.write(row)
            }
        }
    }

    private class RestoreError(message: String, val restart: Boolean = false) : Exception(message)

    private suspend fun finishAttempt(task: DownloadTask) = withContext(disk) {
        task.job = task.job?.let { jobs.finishAttempt(it) }
    }

    private suspend fun prepare(task: DownloadTask, cb: DownloadCallback): File {
        val approved = task.restartApproved
        val (row, original) = withContext(disk) {
            val saved = checkNotNull(task.job)
            val row = try {
                jobs.workspace(saved, approved)
            } catch (e: StaleWork) {
                throw RestoreError(e.message.orEmpty(), true)
            }
            if (row !== saved) {
                task.job = row
                if (task.parseKey.isEmpty()) jobs.write(row)
            }
            row to checkNotNull(jobs.owned(row))
        }
        if (cb.cancelled) throw CancellationException("已取消")
        var key = ""
        try {
            var choice = task.option.choice
            if (task.parseKey.isEmpty()) {
                if (row.token.isEmpty()) throw RestoreError("无法核实原链接，请重新解析。")
                withContext(Dispatchers.Main) { task.stage = "核对原链接和清晰度" }
                val result = runCatching { PyBridge.videoResume(row.token, original.absolutePath, cb) }.getOrNull()
                key = result?.optString("key").orEmpty()
                if (cb.cancelled || result?.optBoolean("cancelled") == true) throw CancellationException("已取消")
                choice = result?.optString("choice").orEmpty()
                if (result == null || key.isEmpty() || choice.isEmpty() || result.has("error"))
                    throw RestoreError(result?.optString("error")?.takeIf { it.isNotBlank() } ?: "暂时无法核实原链接，请稍后继续。")
                if (!approved && (result.optBoolean("restart", true) || task.section != null) &&
                    (row.done > 0 || jobs.hasData(original)))
                    throw RestoreError("原来的缓存无法安全续用，需要从头下载。", true)
            }
            val work = withContext(disk) {
                task.job = jobs.beginAttempt(row, original, checkedByDownload = key.isNotEmpty())
                    ?: throw RestoreError("缓存已变更，不能继续使用。", true)
                original
            }
            withContext(Dispatchers.Main) {
                if (cb.cancelled) throw CancellationException("已取消")
                if (key.isNotEmpty()) {
                    task.option = task.option.copy(choice = choice)
                    task.parseKey = key
                    key = ""
                }
                if (approved) { task.done = 0; task.progress = 0f }
                task.needsRestart = false
                task.restartApproved = false
                task.note = ""
                task.stage = ""
            }
            return work
        } finally {
            if (key.isNotEmpty()) PyBridge.release(key)
        }
    }

    private fun start(task: DownloadTask) {
        if (!task.schedule()) return
        DownloadService.start(app)
        scope.launch {
            slots.withPermit {
                // 排到位置时再在主线程确认一次。每次执行都有独立的回调，也用它识别过期的进度消息。
                lateinit var cb: DownloadCallback
                cb = DownloadCallback { d, t, sp, st ->
                    scope.launch(Dispatchers.Main) progress@{
                        if (!task.accepts(cb)) return@progress
                        // HLS / DASH 的总大小是边下边估的，算出来的百分比会来回跳：数据没变少就不往回退（从头重下时数据会变少，照实写）
                        val p = if (t > 0) (d.toFloat() / t).coerceIn(0f, 1f) else 0f
                        task.progress = if (d >= task.done) maxOf(p, task.progress) else p
                        // 只下一段时，定位好才知道要下多少（这之前 t 是 0）：先不写总大小，按时长估的那个常常比已经下的还小
                        task.done = d; if (t > 0 || task.section != null) task.total = t; task.speed = sp; task.stage = st
                        val now = System.nanoTime()
                        if (task.lastProgressSave == 0L || now - task.lastProgressSave >= 2_000_000_000L) {
                            task.lastProgressSave = now
                            checkpoint(task)
                        }
                    }
                }
                val claimed = withContext(Dispatchers.Main) {
                    val queued = task.status == TaskStatus.QUEUED
                    val ok = NetGuard.claimVideo(task, cb)
                    if (queued && !ok && task.heldByNet) NetGuard.held()
                    ok
                }
                if (!claimed) return@withPermit
                var keep = true                // 身份核对失败或下载失败，保留现有内容
                try {
                    if (cb.cancelled) throw CancellationException("已取消")
                    val work = prepare(task, cb)
                    keep = false
                    val r = if (task.section != null) Clip.download(task, work, cb) { cb.cancelled }
                            else PyBridge.download(task.parseKey, task.option.choice, work.absolutePath, cb, wantSubs,
                                task.pick?.joinToString(",") ?: "")
                    if (r.has("error")) {
                        if (r.optBoolean("restart")) throw RestoreError(r.getString("error"), true)
                        if (cb.cancelled || r.optBoolean("cancelled")) throw CancellationException("已取消")
                        keep = true
                        finishAttempt(task)
                        setStatus(task, TaskStatus.FAILED, r.getString("error"))
                        Notifier.failed(app, task)
                        return@withPermit
                    }
                    val files = r.getJSONArray("files").let { a -> List(a.length()) { File(a.getString(it)) } }
                    val stop = { cb.cancelled }
                    if (stop()) throw CancellationException("已取消")
                    if (r.optBoolean("gallery")) {
                        saveGallery(task, r, files, stop)
                        return@withPermit
                    }
                    var ext = r.optString("ext", "mp4")
                    var mergeNote = ""
                    var output = if (files.size == 2) {
                        setStatus(task, TaskStatus.MERGING)
                        val webm = ext == "webm"          // YouTube 2K/4K 的 VP9 只能合并成 WebM
                        File(work, if (webm) "merged.webm" else "merged.mp4").also {
                            // 封面在主文件发布后单独排队，不让主文件为了封面等下载位。
                            val moreNetwork = task.burn || Storage.location(app) == "tree"
                            mergeNote = merge(stop, moreNetwork) {
                                Muxer.merge(files[0], files[1], it, webm, isCancelled = stop, onProgress = postProgress(task))
                            }
                            // 等下载位时网络可能变了。合并中的任务不会被 NetGuard.check 主动暂停。
                            if (moreNetwork) withContext(Dispatchers.Main) { allowVideoRequest(task) }
                            if (stop()) throw CancellationException("已取消")
                            ext = if (webm) "webm" else "mp4"
                        }
                    } else files[0]
                    // HLS 下载得到的往往是 MPEG-TS（哪怕名字叫 .mp4）：重新封装成标准 MP4，相册缩略图、拖动进度都正常
                    if (r.optBoolean("extractAudio")) {
                        setStatus(task, TaskStatus.CONVERTING)
                        withContext(Dispatchers.Main) { task.stage = "提取音轨" }
                        val audio = File(work, "track.m4a")
                        merge(stop, false) { Muxer.remux(output, audio, audioOnly = true, isCancelled = stop, onProgress = postProgress(task)) }
                        output = audio
                        ext = "m4a"
                    } else if (files.size == 1 && Muxer.isMpegTs(output)) {
                        setStatus(task, TaskStatus.CONVERTING)
                        val mp4 = File(work, "remux.mp4")
                        try {
                            merge(stop, false) { Muxer.remux(output, mp4, isCancelled = stop, onProgress = postProgress(task)) }
                            output = mp4
                            ext = "mp4"
                        } catch (e: CancellationException) {
                            throw e
                        } catch (e: Exception) {
                            mp4.delete()
                            ext = "ts"        // 封装不了就按实际格式保存，文件名和内容一致
                            android.util.Log.w("videodl", "转成 MP4 失败", e)
                            mergeNote = "没能转成 MP4，已按原来的格式（TS）保存，内容是完整的"
                        }
                    }
                    // X 的动图：X 给的是 MP4，转回 GIF（选「MP4 视频」的不转，r 里没有 gif）
                    if (r.has("gif")) {
                        setStatus(task, TaskStatus.CONVERTING)
                        withContext(Dispatchers.Main) { task.stage = "转成 GIF" }
                        val gif = File(work, "out.gif")
                        try {
                            mergeNote = merge(stop, false) { GifMaker.make(output, gif, r.getLong("gif"), stop).note }
                            output = gif
                            ext = "gif"
                        } catch (e: CancellationException) {
                            throw e
                        } catch (e: Exception) {
                            android.util.Log.w("videodl", "转成 GIF 失败", e)
                            gif.delete()
                            mergeNote = "转成 GIF 失败，已存成 MP4 视频（${e.message ?: e.javaClass.simpleName}）"
                        }
                    }
                    val base = Storage.safeName(r.getString("title")) + " [${r.getString("tag")}]"
                    val usedChoice = r.getString("choice")
                    val notes = listOfNotNull(
                        r.optString("fallback").takeIf { it.isNotEmpty() }?.let { "$it 下载失败，已自动改为 ${r.getString("tag")}" },
                        r.optString("note").takeIf { it.isNotEmpty() },         // 「服务器上缺了 2 小段视频（约 4 秒），已跳过」
                        mergeNote.takeIf { it.isNotEmpty() })
                    if (notes.isNotEmpty()) withContext(Dispatchers.Main) { task.note = notes.joinToString("；") }
                    var name = "$base.$ext"
                    var danmakuXml: File? = null

                    // ---- 弹幕版：把弹幕画进视频；失败就保存原视频，不让用户白等
                    if (task.burn) {
                        setStatus(task, TaskStatus.BURNING)
                        try {
                            beforeNetwork(stop)
                            val burned = burnDanmaku(task, work, output, files[0].length(), r.optDouble("start", 0.0), r.optDouble("end", 0.0))
                            output = burned.first
                            danmakuXml = burned.second
                            ext = "mp4"
                            name = "$base [弹幕版].mp4"
                            withContext(Dispatchers.Main) { task.burned = true }
                        } catch (e: CancellationException) {
                            throw e
                        } catch (e: Exception) {
                            withContext(Dispatchers.Main) {
                                task.note = listOf(task.note, "弹幕版生成失败，已保存原视频（${e.message ?: e.javaClass.simpleName}）")
                                    .filter { it.isNotEmpty() }.joinToString("；")
                            }
                        }
                    }

                    // 判断流量和实际写入使用同一个目标，避免排队时切换目录后写到未经检查的云盘。
                    val tree = Storage.tree(app)
                    beforeSaving(tree != null, stop)
                    setStatus(task, TaskStatus.SAVING)
                    task.mime = Storage.mimeOf(ext)
                    if (tree != null) checkTreeRequest(task)
                    val file = Storage.saveMedia(app, output, name, task.mime, tree, stop)
                    val uri = file.uri
                    val subs = r.optJSONArray("subs")
                    val expected = (subs?.length() ?: 0) + (if (danmakuXml != null) 1 else 0) + (if (task.saveCover) 1 else 0)
                    withContext(Dispatchers.Main) {
                        task.savedUri = uri
                        task.beginFinishing(expected > 0)
                    }
                    val where = if (task.mime.startsWith("image/")) Storage.describePictures(app).let { if ('「' in it) it else "「$it」" }
                                else "「${Storage.describe(app)}」"
                    val savedBase = name.substringBeforeLast('.')
                    val outputs = mutableListOf(SavedOutput.capture(app, file, "main", ext))
                    // 自选目录可能是云盘。每次写附件前都重查，不沿用保存主文件时的网络状态。
                    var skippedByNet = false
                    val allowWrite = { tree: Boolean ->
                        val allowed = task.allowExtraWrite(tree, NetGuard.blocked)
                        if (!allowed && !stop()) skippedByNet = true
                        allowed
                    }
                    // 原始弹幕存进「弹幕数据」文件夹（和电脑版一样，留给以后的播放器用）
                    danmakuXml?.takeUnless { stop() }?.let { xml ->
                        runCatching {
                            val saved = Storage.saveExtra(app, xml, "$savedBase.xml", "text/xml", Storage.DANMAKU_FOLDER, stop, allowWrite)
                            outputs += SavedOutput.capture(app, saved, "danmaku", "xml")
                        }
                    }
                    // 字幕放进「字幕」文件夹，文件名和视频同名（如 标题 [1080P].zh-CN.srt）：主文件夹里只有视频
                    var subCount = 0
                    for (i in 0 until (subs?.length() ?: 0)) {
                        if (stop()) break
                        runCatching {
                            val sub = subs!!.getJSONObject(i)
                            val saved = Storage.saveExtra(app, File(sub.getString("path")),
                                "$savedBase.${sub.getString("lang")}.${sub.optString("ext", "srt")}", "application/x-subrip",
                                Storage.SUBS_FOLDER, stop, allowWrite)
                            outputs += SavedOutput.capture(app, saved, "subtitle", sub.optString("ext", "srt"))
                            subCount++
                        }
                    }
                    val cover = if (task.saveCover && beforeCover(stop) && withContext(Dispatchers.Main) {
                        // 下载封面需要网络，即使最终写的是本机相册。
                        allowWrite(true)
                    }) saveCover(task.parseKey, Storage.safeName(r.getString("title")), work, cb, allowWrite) else null
                    if (cover != null) outputs += SavedOutput.capture(app, cover, "cover", "jpg")
                    release()
                    withContext(Dispatchers.Main) { task.finishExtras(outputs.size - 1 < expected, skippedByNet) }
                    val coverOk = cover != null
                    task.outputs = outputs
                    val suffix = (task.section?.let { (a, b) -> "] [片段 ${Clip.label(a)}-${Clip.label(b)}" } ?: "") +      // 和电脑版记的一样
                        if (task.burned) DownloadTask.DANMAKU_SUFFIX else ""
                    task.historyId = runCatching { PyBridge.historyAdd(task.parseKey, usedChoice, uri.toString(), output.length(), outputs, suffix) }.getOrDefault(0L)
                    finishAttempt(task)
                    withContext(Dispatchers.Main) {
                        task.savedWhere = where
                        task.savedTag = r.getString("tag")
                        // 完成后显示存下来的文件真正的大小：下载时的是音视频两路加起来的（有的还是估计的），弹幕版更是重新编码过
                        task.done = output.length()
                        task.total = output.length()
                        task.subCount = subCount
                        task.coverSaved = coverOk
                        task.progress = 1f
                        PyBridge.release(task.parseKey)
                        task.status = TaskStatus.DONE
                        val extras = listOfNotNull(
                            if (task.burned) "弹幕版" else null,
                            if (subCount > 0) "$subCount 个字幕" else null,
                            if (coverOk) "封面" else null,
                        )
                        onMessage?.invoke("✓ 已保存到$where" +
                            if (extras.isNotEmpty()) "（${extras.joinToString("、")}）" else "")
                        task.deliver({ (app as LinkApplication).cloud.uploadTask(it) }, onDone)
                    }
                    Notifier.done(app, task)
                } catch (e: RestoreError) {
                    keep = true
                    if (e.restart) withContext(disk) {
                        task.job = task.job?.let { jobs.rejectWork(it) }
                    }
                    withContext(Dispatchers.Main) {
                        task.restartApproved = false
                        task.note = e.message.orEmpty()
                        task.needsRestart = task.needsRestart || e.restart
                        task.status = if (task.cancelling) TaskStatus.CANCELLED else TaskStatus.PAUSED
                        task.speed = 0
                    }
                } catch (e: CancellationException) {
                    // 刚下完、正在合并时赶上暂停：也记成暂停，继续时文件都在，直接重新合并
                    finishAttempt(task)
                    withContext(Dispatchers.Main) {
                        // 重试或继续可能在后台清理之前发生，先定下这次的文件要不要留。
                        keep = task.pausing
                        task.status = if (keep) TaskStatus.PAUSED else TaskStatus.CANCELLED
                        task.error = if (keep) "" else "已取消"
                        task.speed = 0
                    }
                } catch (e: Exception) {
                    finishAttempt(task)
                    setStatus(task, TaskStatus.FAILED, e.message ?: e.javaClass.simpleName)
                    Notifier.failed(app, task)
                } finally {
                    // 暂停的留着，继续时接着下。合并、保存时出错的不留：万一是下坏了，重试要从头下
                    withContext(Dispatchers.Main) { checkpoint(task, clear = !keep).join() }
                }
            }
            // 流量保护暂停到一半时已经连回 Wi-Fi（或用户同意用流量）：停下来后马上接着下
            withContext(Dispatchers.Main) {
                task.stopped()
                if (task in tasks) {
                    if (task.status == TaskStatus.QUEUED) start(task) else NetGuard.onVideoStopped(task)
                }
            }
        }
    }

    /** 图文帖：图片（和实况视频）存进相册的「链接解析下载器/<标题>」文件夹；只有一张图时直接放在「链接解析下载器」里 */
    private suspend fun VideoSlots.Permit.saveGallery(task: DownloadTask, r: org.json.JSONObject, files: List<File>, stop: () -> Boolean) {
        val tree = Storage.tree(app)
        beforeSaving(tree != null, stop)
        setStatus(task, TaskStatus.SAVING)
        val title = Storage.safeName(r.getString("title"), 40)
        // 帖子里不止一张（只选了其中一张也算）：放进以标题命名的文件夹、保留原来的序号，以后补下别的不会乱
        val multi = files.size > 1 || r.optInt("count", files.size) > 1
        val folder = if (multi) title else ""
        val outputs = mutableListOf<SavedOutput>()
        val numbers = r.getJSONArray("numbers")
        var total = 0L
        for ((i, f) in files.withIndex()) {
            if (stop()) throw CancellationException("已取消")
            val mime = Storage.mimeOf(f.extension)
            val ext = if (f.name.endsWith(".MP.jpg")) "MP.jpg" else f.extension        // 动态照片：相册靠这个结尾认
            val number = numbers.getInt(i)
            val role = if (mime.startsWith("video/")) "live" else "image"
            outputs += task.gallery.save(number, role, ext, { it.unchanged(app) }) {
                if (tree != null) checkTreeRequest(task)
                val file = Storage.saveToPictures(app, f, folder, if (multi) f.name else "$title.$ext", mime, tree, stop)
                SavedOutput.capture(app, file, role, ext, number)
            }
            if (i == 0) task.mime = mime
            total += f.length()
        }
        setStatus(task, TaskStatus.FINISHING)
        val usedChoice = r.getString("choice")
        val first = Uri.parse(outputs.first().uri)
        task.outputs = outputs
        task.historyId = runCatching { PyBridge.historyAdd(task.parseKey, usedChoice, first.toString(), total, outputs) }.getOrDefault(0L)
        finishAttempt(task)
        val count = r.optInt("images", r.optInt("count", files.size))
        val where = Storage.describePictures(app).let { w ->
            if (w.startsWith("相册「")) w.dropLast(1) + (if (folder.isNotEmpty()) "/$folder" else "") + "」"
            else "「$w" + (if (folder.isNotEmpty()) "/$folder" else "") + "」"
        }
        withContext(Dispatchers.Main) {
            task.savedUri = first
            task.savedWhere = where
            task.savedTag = r.getString("tag")
            task.done = total
            task.total = total
            task.progress = 1f
            PyBridge.release(task.parseKey)
            task.status = TaskStatus.DONE
            onMessage?.invoke("✓ 已保存 $count 张图片到$where")
            task.deliver({ (app as LinkApplication).cloud.uploadTask(it) }, onDone)
        }
        Notifier.done(app, task)
    }

    /** 返回 (弹幕版视频, 原始弹幕 XML) */
    private suspend fun burnDanmaku(task: DownloadTask, work: File, video: File, videoStreamBytes: Long,
                                    start: Double, end: Double): Pair<File, File> {
        if (burnLock.isLocked) withContext(Dispatchers.Main) { task.stage = "等前一个弹幕版生成完"; task.progress = 0f }
        return burnLock.withBurnSlot({ task.isCancelled }) {
            burnDanmakuNow(task, work, video, videoStreamBytes, start, end)
        }
    }

    // 主线程调用。等待合并、编码器或写入文件期间，流量保护可能已经生效。
    private suspend fun checkTreeRequest(task: DownloadTask) = withContext(Dispatchers.Main) {
        if (!allowVideoRequest(task)) throw CancellationException("已取消")
    }

    private fun allowVideoRequest(task: DownloadTask): Boolean {
        if (task.isCancelled) return false
        if (!NetGuard.blocked || task.exemptNet) return true
        task.heldByNet = true
        task.pausing = true
        task.callback?.cancelled = true
        NetGuard.held()
        return false
    }

    private suspend fun burnDanmakuNow(task: DownloadTask, work: File, video: File, videoStreamBytes: Long,
                                       start: Double, end: Double): Pair<File, File> {
        withContext(Dispatchers.Main) {
            if (!allowVideoRequest(task)) throw CancellationException("已取消")
            task.stage = "获取弹幕"
            task.progress = 0f
        }
        val dm = PyBridge.danmakuPrepare(task.parseKey, task.option.choice, File(work, "dm").absolutePath, start, end, danmakuArea, task.callback)
        if (task.isCancelled) throw CancellationException("已取消")
        if (dm.has("error")) error(dm.getString("error"))
        val layout = DanmakuBurner.loadLayout(File(dm.getString("layout")))
        val out = File(work, "danmaku.mp4")
        withContext(Dispatchers.Main) { task.stage = "${layout.items.size} 条弹幕" }
        val run = task.callback
        val want = danmakuFps
        withContext(Dispatchers.Main) { task.stage = "${layout.items.size} 条弹幕 · ${want} 帧" }
        val got = DanmakuBurner.burn(app, video, out, layout, videoStreamBytes, want, danmakuHevc, danmakuPreferFps,
            onPlan = { plan ->       // 实际用的方案（可能和想要的不一样：降了帧率 / 分辨率、换了 H.265）
                if (task.callback === run && task.status == TaskStatus.BURNING && run?.cancelled == false)
                    task.stage = "${layout.items.size} 条弹幕 · ${plan.fps} 帧" +
                    (if (plan.outH != 0 && plan.note.contains("降为")) " · ${DanmakuGl.resLabel(minOf(plan.outW, plan.outH))}" else "") +
                    (if (plan.hevc) " · H.265" else "")
            },
            onProgress = { p -> if (task.callback === run && task.status == TaskStatus.BURNING && run?.cancelled == false) task.progress = p / 100f },
            isCancelled = { task.callback?.cancelled == true })
        withContext(Dispatchers.Main) {
            task.diag = got.diag
            // 和设置的不一样（降了帧率 / 换了编码 / 降了分辨率）：把真实的原因告诉用户
            if (got.note.isNotEmpty()) task.note = listOf(task.note, got.note).filter { it.isNotEmpty() }.joinToString("；")
        }
        return out to File(dm.getString("xml"))
    }

    /** 下载封面并存到相册；失败不影响视频。 */
    fun saveCover(key: String, safeTitle: String, work: File, cb: DownloadCallback? = null,
                  allowWrite: (Boolean) -> Boolean = { true }): Storage.Written? = runCatching {
        val r = PyBridge.cover(key, File(work, "cover").absolutePath, cb)
        if (r.has("error")) error(r.getString("error"))
        Storage.saveCover(app, File(r.getString("path")), "$safeTitle [封面]", allowWrite) { cb?.cancelled == true }
    }.getOrNull()

    /**
     * 合并、转换时干活的线程报进度 → 任务卡片上的百分比和「还要约几秒」。
     * 报得很密（FFmpeg 每 0.2 秒，系统的办法每 64 帧）：数字变了才动界面
     */
    private fun postProgress(task: DownloadTask): (Float) -> Unit {
        val meter = EtaMeter()
        val status = task.status
        var shown = -1 to -1
        return { f ->
            val left = meter.update(f)
            val now = (meter.fraction * 100).toInt() to left
            if (now != shown) {
                if (left != shown.second) android.util.Log.i("videodl", "合并、转换 ${now.first}%，估计还要 $left 秒")
                shown = now
                val p = meter.fraction
                scope.launch(Dispatchers.Main) {
                    if (task.status == status) { task.postProgress = p; task.postLeft = left }      // 这一步已经过去了就不写
                }
            }
        }
    }

    private suspend fun setStatus(task: DownloadTask, status: String, error: String = "") =
        withContext(Dispatchers.Main) {
            task.status = status
            task.error = error
            task.postProgress = 0f; task.postLeft = -1
            if (status != TaskStatus.RUNNING) task.speed = 0
            if (status == TaskStatus.SAVING) checkpoint(task).join()
        }
}

/** 等上一条弹幕版释放编码器时也能取消，只释放本次拿到的锁。 */
internal suspend fun <T> Mutex.withBurnSlot(stopped: () -> Boolean, run: suspend () -> T): T {
    while (!tryLock()) {
        if (stopped()) throw CancellationException("已取消")
        delay(100)
    }
    try {
        if (stopped()) throw CancellationException("已取消")
        return run()
    } finally {
        unlock()
    }
}
