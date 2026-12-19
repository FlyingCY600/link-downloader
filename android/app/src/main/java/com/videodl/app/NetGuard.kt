package com.videodl.app

import android.app.Application
import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.util.Log
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import org.json.JSONArray
import org.json.JSONObject

/**
 * 流量保护：盯着系统的默认网络。从 Wi-Fi 换到移动数据（或连上「按流量计费」的热点）时，按设置「用移动数据时」
 * 暂停正在下的任务（视频、网盘、BT、Telegram、软件自己的新版安装包）和谷歌云盘上传，连回 Wi-Fi 自动继续。在移动数据下新加的下载也一样先暂停着。
 *  - ask（默认）：暂停并问【继续用流量下载】【等连上 Wi-Fi】；选了继续，这段用移动数据的时间里不再问
 *    （连上 Wi-Fi 满 1 分钟后忘掉，下次换到移动数据再问；Wi-Fi 信号边缘来回切换时不反复问）
 *  - continue：照常下载
 *  - wifi：只用 Wi-Fi 下载，换到移动数据就暂停，不弹窗（通知里仍可以让暂停的这些继续）
 * 只恢复「流量保护暂停的」任务，用户自己暂停的不动；用户在移动数据下自己点了「继续」的任务不再拦。
 * 状态只在主线程改。
 */
object NetGuard {
    private const val TAG = "net-guard"

    /** 当前默认网络是不是计费网络（移动数据、按流量计费的热点）。断网时保持上一次的值 */
    var metered by mutableStateOf(false)
        private set
    /** 设置「用移动数据时」：ask / continue / wifi */
    var mode by mutableStateOf("ask")
        private set
    /** 这段用移动数据的时间里选过「继续用流量下载」 */
    var allowMetered by mutableStateOf(false)
        private set
    /** 界面上要弹「正在用移动数据」的对话框 */
    var asking by mutableStateOf(false)
        private set
    var onMessage: ((String) -> Unit)? = null

    /**
     * 流量保护暂停的网盘引擎任务（网盘、BT、Telegram）。连回 Wi-Fi 时还没停下来的（例如 BT 正在核对数据，
     * 要等一会儿才真正停）留在这里，停下来后马上接着下（[onPanTasks]）
     */
    private val heldPan = mutableSetOf<String>()
    private var restored = false        // 上次关掉 App 时还在等 Wi-Fi 的，已经接上了
    private val exemptPan = mutableSetOf<String>()    // 用户在移动数据下自己点了继续的网盘任务
    private val main = Handler(Looper.getMainLooper())
    private var appCtx: Application? = null
    private var networkKnown = false
    private var cloudAsked = false
    private var told = false            // 提醒过「下载已暂停」，还没收掉

    /** 在不计费的网络上待满 1 分钟：忘掉「继续用流量」的选择和用户自己点过继续的任务，下次换到移动数据重新拦 */
    private val forgetConsent = Runnable {
        allowMetered = false
        exemptPan.clear()
        DownloadRepo.tasks.forEach { it.exemptNet = false }
        AppUpdate.forgetConsent()
    }

    /** 现在不该用流量下载 */
    val blocked get() = blocks(mode, metered = metered, allowed = allowMetered)

    /** 拦不拦，只看这三样：设置、在不在用流量、这段时间里选过「继续用流量下载」没有（判定表见 NetGuardTest） */
    internal fun blocks(mode: String, metered: Boolean, allowed: Boolean) =
        metered && when (mode) { "continue" -> false; "wifi" -> true; else -> !allowed }

    internal fun afterLogin(provider: String, tasks: Collection<PanTask>, known: Boolean = networkKnown,
                            protect: Boolean = blocked, pause: (List<String>) -> Unit, resume: (List<String>) -> Unit) {
        val again = tasks.filter { it.provider == provider && it.status == TaskStatus.FAILED && it.needLogin }.map { it.id }
        if (again.isEmpty()) return
        // 登录成功不是手动点继续。网络类型尚未确认时也先留在原地。
        if (!known || protect) pause(again) else resume(again)
    }

    /** 有流量保护暂停着的任务（前台服务据此保持运行：连回 Wi-Fi 时才能自动继续） */
    val holding get() = DownloadRepo.tasks.any { it.status == TaskStatus.PAUSED && it.heldByNet } ||
        heldPan.any { PanEngine.tasks[it]?.status == TaskStatus.PAUSED } || AppUpdate.held || CloudKeepAlive.held

    fun attach(ctx: Application) {
        if (appCtx != null) return
        appCtx = ctx
        val cm = ctx.getSystemService(ConnectivityManager::class.java) ?: return
        runCatching {
            cm.registerDefaultNetworkCallback(object : ConnectivityManager.NetworkCallback() {
                override fun onCapabilitiesChanged(network: Network, caps: NetworkCapabilities) {
                    val first = !networkKnown
                    networkKnown = true
                    onMetered(!free(caps))
                    if (first) wakeVideos()
                    if (first && heldPan.isNotEmpty()) {
                        if (blocked && !told) held()
                        resumeHeldPan()
                    }
                }
                override fun onLost(network: Network) {
                    networkKnown = false
                    CloudKeepAlive.setBlocked(true)
                }
            }, main)
        }.onFailure { Log.w(TAG, "监听网络失败", it) }
    }

    /** 这个网络不计费（Wi-Fi、网线） */
    private fun free(caps: NetworkCapabilities): Boolean {
        if (caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_METERED)) return true
        if (Build.VERSION.SDK_INT >= 30 && caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_TEMPORARILY_NOT_METERED)) return true
        // 开着 VPN（翻墙）时，默认网络是 VPN。多数 VPN App 没声明「不计费」，系统就把 VPN 一律算成计费网络，
        // 在家连着 Wi-Fi 也是。VPN 的网络信息里带着它底下实际走的网络类型，按这个判断：只有走移动数据才算计费
        if (caps.hasTransport(NetworkCapabilities.TRANSPORT_VPN))
            return caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) ||
                caps.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET) ||
                !caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR)
        return false
    }

    fun changeMode(m: String) {
        val old = blocked
        mode = m
        syncCloud()
        if (old && !blocked) release() else if (!old && blocked) check()
        if (!networkKnown && !guardVideo) wakeVideos()
    }

    private val guardVideo get() = blocks(mode, metered = true, allowed = allowMetered)

    /** 恢复旧视频前若首个回调还没到，主动核对本次默认网络。快照不能当成以后一直有效的回调。 */
    internal fun claimVideo(task: DownloadTask, cb: DownloadCallback): Boolean {
        if (networkKnown || task.parseKey.isNotEmpty() || !guardVideo || task.exemptNet)
            return task.claimVideo(networkKnown, guardVideo, blocked, cb)
        val caps = runCatching {
            val cm = appCtx?.getSystemService(ConnectivityManager::class.java) ?: return@runCatching null
            cm.getNetworkCapabilities(cm.activeNetwork)
        }.getOrNull()
        return task.claimVideo(caps != null, true, caps != null && !free(caps), cb)
    }

    private fun wakeVideos() {
        // 首次上报的 Wi-Fi 和初始值相同，不能只等计费状态发生变化。
        DownloadRepo.tasks.filter { it.retryWhenKnown(blocked) }.forEach { DownloadRepo.resume(it) }
    }

    private fun onMetered(m: Boolean) {
        val changed = m != metered
        metered = m
        syncCloud()
        if (!changed) return
        main.removeCallbacks(forgetConsent)
        if (!m) {
            main.postDelayed(forgetConsent, 60_000)
            release()
        } else check()
    }

    /** 包括重新打开应用时从磁盘恢复的队列。等 Wi-Fi 时保留服务，但不占用唤醒锁。 */
    fun cloudPending(count: Int) {
        val first = (count > 0 || CloudKeepAlive.waitingForCopy == 1) && CloudKeepAlive.pending == 0
        CloudKeepAlive.pending = count
        if (first) appCtx?.let { DownloadService.start(it) }
        syncCloud()
    }

    private fun syncCloud() {
        CloudKeepAlive.setBlocked(!networkKnown || blocked)
        // 只用 Wi-Fi 时，单独同意下载也不能顺带放行自动备份。
        if (!CloudKeepAlive.held || mode != "ask") cloudAsked = false
        else if (networkKnown && !cloudAsked) {
            cloudAsked = true
            held()
        }
    }

    /**
     * 不该用流量时，把正在下 / 排队的都暂停（网络变成计费、改了设置、网盘引擎的任务有变化时调用；前台服务每秒也调一次）。
     * 暂停了新任务时提醒用户。
     */
    fun check() {
        if (!blocked || appCtx == null) return
        var n = DownloadRepo.tasks.filter { it.status == TaskStatus.QUEUED || it.status == TaskStatus.RUNNING }
            .count { DownloadRepo.pause(it, byNet = true) }
        val pan = PanEngine.tasks.values.filter { it.active && it.id !in exemptPan && it.id !in heldPan }.map { it.id }
        if (pan.isNotEmpty()) {
            holdForNetwork(pan) { done ->
                PanEngine.call("pauseMany", JSONObject().put("ids", JSONArray(pan)), save = done)
            }
            n += pan.size
        }
        if (AppUpdate.pauseForNet()) n++
        if (n > 0) held()
    }

    internal fun holdForNetwork(ids: List<String>, send: ((Any?, String) -> Unit) -> Unit) {
        heldPan += ids
        saveHeld()
        send { _, error ->
            // 发送失败不能一直算作已暂停。下一次流量保护检查重新尝试，已暂停的仍可恢复。
            if (error.isNotEmpty()) {
                heldPan.removeAll(ids.filter { PanEngine.tasks[it]?.status != TaskStatus.PAUSED }.toSet())
                saveHeld()
            }
        }
    }

    /** 有任务被流量保护暂停了：问用户（ask）+ 通知栏提醒，前台服务保持运行 */
    fun held() {
        val ctx = appCtx ?: return
        if (mode == "ask") asking = true
        told = true
        Notifier.metered(ctx, remaining())
        // 扫码时人还在网盘 App 里，安卓 12 起可能暂不允许从后台启动服务。
        runCatching { DownloadService.start(ctx) }
    }

    /** 连回不计费的网络，或者用户同意用流量：恢复流量保护暂停的任务 */
    private fun release() {
        asking = false
        val ctx = appCtx ?: return
        Notifier.cancelMetered(ctx)
        val videos = DownloadRepo.tasks.filter { it.status == TaskStatus.PAUSED && it.heldByNet }
        videos.forEach { DownloadRepo.resume(it) }
        val pan = resumeHeldPan()
        val update = AppUpdate.resumeFromNet()
        if (videos.isNotEmpty() || pan > 0 || update) {
            DownloadService.start(ctx)
            onMessage?.invoke(if (metered) "继续用流量下载" else "已连上 Wi-Fi，继续下载")
        }
    }

    /**
     * 恢复流量保护暂停的、现在可以下的（已经不拦了，或者用户同意了这个任务）。还没停下来的留着，
     * 停下来后由 [onPanTasks] 接着恢复。返回恢复了几个
     */
    private fun resumeHeldPan(): Int {
        if (!networkKnown) return 0
        val pan = heldPan.filter { PanEngine.tasks[it]?.status == TaskStatus.PAUSED && (!blocked || it in exemptPan) }
        heldPan -= pan.toSet()
        // 重新登录后，确认暂停的事件可能比别的任务晚到。
        heldPan.retainAll { waitingForPause(PanEngine.tasks[it]) }
        saveHeld()
        if (pan.isNotEmpty()) PanEngine.call("resumeMany", JSONObject().put("ids", JSONArray(pan)))
        return pan.size
    }

    private fun waitingForPause(t: PanTask?) = t != null && (t.active || t.status == TaskStatus.PAUSED ||
        t.status == TaskStatus.FAILED && t.needLogin)

    internal fun holdAfterLogin(provider: String, loginId: String, ids: List<String>) {
        exemptPan -= ids.toSet()
        holdForNetwork(ids) { done ->
            PanEngine.call("pauseMany", JSONObject().put("ids", JSONArray(ids)).put("provider", provider).put("loginId", loginId), save = done)
        }
        if (networkKnown && blocked) held()
    }

    internal fun loggedOut(provider: String) {
        val ids = PanEngine.tasks.values.filter { it.provider == provider }.map { it.id }.toSet()
        exemptPan -= ids
        userPausedPan(ids)
    }

    /** 等 Wi-Fi 的网盘任务记在手机里：App 被关掉、更新以后重新打开，连上 Wi-Fi 照样自己接着下，不会变成「已暂停」一直停着 */
    private fun saveHeld() {
        if (restored) prefs?.edit()?.putStringSet("held", heldPan.toSet())?.apply()
    }

    private val prefs get() = appCtx?.getSharedPreferences("pan", Context.MODE_PRIVATE)

    /** 网盘引擎的任务有变化：在移动数据下新开始的任务先暂停；暂停到一半已经不拦了的，停下来后接着下 */
    fun onPanTasks() {
        if (!restored && PanEngine.tasksLoaded) {
            restored = true
            // 关掉时还没停下来的，引擎会自己接着下：不算等 Wi-Fi 的，下面照样拦
            heldPan += prefs?.getStringSet("held", null).orEmpty().filter { PanEngine.tasks[it]?.status == TaskStatus.PAUSED }
            if (heldPan.isNotEmpty()) told = true
        }
        if (blocked) check()
        if (heldPan.isNotEmpty()) resumeHeldPan()
    }

    /** 视频任务刚停下来：要是这时已经不拦了（暂停到一半连回了 Wi-Fi），马上接着下 */
    fun onVideoStopped(task: DownloadTask) {
        if (task.status == TaskStatus.PAUSED && task.heldByNet && !blocked &&
            (task.parseKey.isNotEmpty() || networkKnown || !guardVideo || task.exemptNet)) DownloadRepo.resume(task)
    }

    /**
     * 对话框 / 通知里选了「继续用流量下载」：这段用移动数据的时间里不再拦（ask）；
     * 只用 Wi-Fi（wifi）时只让现在暂停着的这些继续，新加的下载照样等 Wi-Fi
     */
    fun continueOnMetered() {
        allowMetered = true
        syncCloud()
        DownloadRepo.tasks.filter { it.heldByNet }.forEach { it.exemptNet = true }
        exemptPan += heldPan
        AppUpdate.allowMetered()
        release()
    }

    /** 更新窗口里点了「用流量下载」：只放行软件的新版安装包，暂停着的别的下载照样等 Wi-Fi */
    fun continueUpdate() {
        AppUpdate.allowMetered()
        AppUpdate.resumeFromNet()
    }

    /** 前台服务每秒调一次：停着等 Wi-Fi 的都取消了（或者单独放行了），「下载已暂停」的提醒和对话框也收掉。
     *  留着的话，点里面的「继续用流量下载」会把以后新加的下载放行 */
    fun tidy() {
        if (!told || AppUpdate.held || CloudKeepAlive.held || DownloadRepo.tasks.any { it.heldByNet && (it.active || it.status == TaskStatus.PAUSED) } ||
            heldPan.any { waitingForPause(PanEngine.tasks[it]) }) return
        told = false
        asking = false
        appCtx?.let { Notifier.cancelMetered(it) }
    }

    /** 对话框里选了「等连上 Wi-Fi」（或者关掉了对话框）：任务继续暂停着 */
    fun waitForWifi() {
        asking = false
    }

    /**
     * 用户自己点了网盘引擎任务（网盘、BT、Telegram）的「继续」。返回现在可以交给引擎继续的。
     * 不拦流量时全部照常。拦着时：卡片已经写着等 Wi-Fi 的，再点继续就是同意这几个用流量；
     * 自己暂停的和新加的下载一样先等 Wi-Fi 或询问，不发给引擎；失败重试的照常交给引擎，开始后由 [check] 按新任务拦下。
     */
    fun userResumedPan(ids: Collection<String>): List<String> {
        val all = ids.toList()
        if (!blocked) {
            heldPan -= all.toSet()
            saveHeld()
            return all
        }
        val agreed = all.filter { it in heldPan }
        val mine = all.filter { it !in heldPan && PanEngine.tasks[it]?.status == TaskStatus.PAUSED }
        heldPan -= agreed.toSet()
        exemptPan += agreed
        heldPan += mine
        saveHeld()
        if (mine.isNotEmpty()) held()
        return all - mine.toSet()
    }

    /** 用户自己暂停了网盘任务：连回 Wi-Fi 时不替用户继续 */
    fun userPausedPan(ids: Collection<String>) {
        heldPan -= ids.toSet()
        saveHeld()
    }

    /** 流量保护暂停的任务还剩多少没下（字节；不知道大小的不算） */
    fun remaining(): Long =
        DownloadRepo.tasks.filter { it.status == TaskStatus.PAUSED && it.heldByNet }.sumOf { maxOf(0L, it.total - it.done) } +
            heldPan.mapNotNull { PanEngine.tasks[it] }.sumOf { if (it.size > 0) maxOf(0L, it.size - it.downloaded) else 0L } +
            (if (AppUpdate.held) AppUpdate.remaining else 0L) +
            (if (CloudKeepAlive.held) maxOf(0L, CloudKeepAlive.total - CloudKeepAlive.done) else 0L)

    /** 这个网盘引擎任务是流量保护暂停的 */
    fun isHeld(panId: String) = panId in heldPan

    /** 流量保护暂停着几个任务 */
    fun heldCount(): Int = DownloadRepo.tasks.count { it.status == TaskStatus.PAUSED && it.heldByNet } +
        heldPan.count { PanEngine.tasks[it]?.status == TaskStatus.PAUSED } + (if (AppUpdate.held) 1 else 0) +
        (if (CloudKeepAlive.held) CloudKeepAlive.pending + CloudKeepAlive.waitingForCopy else 0)
}
