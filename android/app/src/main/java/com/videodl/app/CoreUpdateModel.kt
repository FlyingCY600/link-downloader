package com.videodl.app

import android.app.Application
import android.content.Context
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.lifecycle.viewModelScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject

internal class CoreUpdateModel(private val vm: MainViewModel) {
    // ------------------------------------------------------------ 解析内核 / 软件更新（状态）
    var coreInfo by mutableStateOf<CoreInfo?>(null)
    var coreBusy by mutableStateOf(false)
    var coreProgress by mutableStateOf(0f)
    var coreStatus by mutableStateOf("")
    var autoCoreUpdate by mutableStateOf(true)
    var coreChannel by mutableStateOf("stable")                // 内核更新通道：stable 稳定版 / nightly 预览版
    var coreNew by mutableStateOf("")                          // 解析失败后查到的新内核版本（失败卡片上出现「更新内核后重试」）
    private var coreCheckedOnFailure = false                   // 解析失败触发的检查：每次启动最多一次
    var coreUpToDate = false                           // 那次检查查到内核已经是最新的

    var checkAppUpdate by mutableStateOf(true)
    var appRelease by mutableStateOf<AppRelease?>(null)        // 查到的新版本
    var appCheckBusy by mutableStateOf(false)
    var appCheckStatus by mutableStateOf("")
    var showAppUpdate by mutableStateOf(false)                 // 新版本窗口（点了首页的提示条才打开）
    var appBannerHidden by mutableStateOf(false)               // 这次打开 App 期间，首页的新版本提示条被关掉了

    // ------------------------------------------------------------ 解析内核在线更新
    // 网站改版（尤其 YouTube）导致解析失败时，更新 yt-dlp 通常就能恢复，不用等新的 APK。
    // 新内核下载到 App 私有目录，下次启动 App 时生效（Python 里已经加载的旧版本没法热替换）。

    fun onUnmeteredNetwork(): Boolean = runCatching {
        val cm = vm.getApplication<Application>().getSystemService(Context.CONNECTIVITY_SERVICE) as android.net.ConnectivityManager
        cm.activeNetwork != null && !cm.isActiveNetworkMetered
    }.getOrDefault(false)

    fun refreshCore() {
        vm.viewModelScope.launch(Dispatchers.IO) {
            if (!vm.awaitReady()) return@launch
            val o = runCatching { PyBridge.coreInfo() }.getOrNull() ?: return@launch
            withContext(Dispatchers.Main) { coreInfo = coreInfoOf(o) }
        }
    }

    val corePending get() = coreInfo?.pending == true

    fun updateCore(manual: Boolean = true) {
        if (coreBusy) return
        coreBusy = true
        coreProgress = 0f
        if (manual) coreStatus = "正在检查新版本…"
        vm.viewModelScope.launch(Dispatchers.IO) {
            if (!vm.awaitReady { coreBusy = false; coreStatus = AppInit.ERROR }) return@launch
            val r = runCatching {
                PyBridge.coreUpdate(coreChannel) { p ->
                    vm.viewModelScope.launch(Dispatchers.Main) {
                        coreProgress = p
                        if (manual) coreStatus = "正在下载新内核 ${(p * 100).toInt()}%"
                    }
                }
            }.getOrElse { JSONObject().put("ok", false).put("error", it.message ?: "未知错误") }
            if (r.optBoolean("ok")) vm.prefs.edit().putLong("core_checked_at", System.currentTimeMillis()).apply()
            val info = runCatching { PyBridge.coreInfo() }.getOrNull()
            withContext(Dispatchers.Main) {
                coreBusy = false
                if (info != null) coreInfo = coreInfoOf(info)
                val ok = r.optBoolean("ok")
                val pending = ok && r.optBoolean("pending")
                coreStatus = when {
                    !ok -> if (manual) "更新失败：" + r.optString("error") else ""       // 自动更新失败不打扰
                    pending -> "已下载 ${r.optString("new")}，重启 App 后生效"
                    manual -> "已经是最新版本（${r.optString("new")}）"
                    else -> ""
                }
                if (pending) vm.toast(if (manual) "新内核已下载，重启 App 后生效"
                                   else "解析内核已自动更新到 ${r.optString("new")}，下次打开 App 时生效")
                else if (manual && !ok) vm.toast("内核更新失败")
            }
        }
    }

    fun resetCore() {
        vm.viewModelScope.launch(Dispatchers.IO) {
            runCatching { PyBridge.coreReset() }
            val info = runCatching { PyBridge.coreInfo() }.getOrNull()
            withContext(Dispatchers.Main) {
                if (info != null) coreInfo = coreInfoOf(info)
                val restart = coreInfo?.active == true
                coreStatus = if (restart) "已恢复为内置版本，重启 App 后生效" else ""
                vm.toast("已恢复为内置版本" + if (restart) "，重启 App 后生效" else "")
            }
        }
    }

    fun changeCoreChannel(channel: String) {
        coreChannel = channel
        vm.prefs.edit().putString("core_channel", channel).apply()
        vm.toast(if (channel == "nightly") "预览版：每天更新，网站改版后修得最快，偶尔会有新问题" else "稳定版")
    }

    /** 解析失败、报错像是内核过期了：马上查一次有没有新内核（每次启动最多一次） */
    fun checkCoreOnFailure() {
        if (coreCheckedOnFailure || coreNew.isNotEmpty()) return
        coreCheckedOnFailure = true
        vm.viewModelScope.launch(Dispatchers.IO) {
            val r = runCatching { PyBridge.coreLatest(coreChannel) }.getOrNull() ?: return@launch
            val info = runCatching { PyBridge.coreInfo() }.getOrNull()
            withContext(Dispatchers.Main) {
                if (info != null) coreInfo = coreInfoOf(info)
                if (r.optBoolean("newer") || corePending) coreNew = r.optString("latest")
                else if (r.optBoolean("uptodate")) {
                    // 已经是最新的内核：失败卡片别再说「更新解析内核后才能解析」
                    coreUpToDate = true
                    vm.items.filter { it.state == "error" && it.outdated && it.latestError.isNotEmpty() }
                        .forEach { it.error = it.latestError }
                }
            }
        }
    }

    /**
     * 失败卡片上的「更新内核后重试」：下载新内核 → 记下要重试的链接 → 重启 App（[restart]）→ 启动后自动重新解析。
     * 有下载在进行时不重启（会打断下载），提示一下。
     */
    fun updateCoreAndRetry(restart: () -> Unit) {
        if (coreBusy) return
        if (!canRestart) { vm.toast("有下载正在进行，下载完再更新内核"); return }
        coreBusy = true
        coreProgress = 0f
        vm.toast("正在下载新的解析内核，完成后自动重启并重新解析…")
        vm.viewModelScope.launch(Dispatchers.IO) {
            val r = if (corePending) JSONObject().put("ok", true).put("pending", true) else runCatching {
                PyBridge.coreUpdate(coreChannel) { p -> vm.viewModelScope.launch(Dispatchers.Main) { coreProgress = p } }
            }.getOrElse { JSONObject().put("ok", false).put("error", it.message ?: "未知错误") }
            withContext(Dispatchers.Main) {
                coreBusy = false
                if (!r.optBoolean("ok") || !r.optBoolean("pending")) {
                    vm.toast(if (r.optBoolean("ok")) "已经是最新的解析内核了" else "内核更新失败：" + r.optString("error"))
                    return@withContext
                }
                val urls = vm.items.filter { it.state == "error" && it.outdated }.map { it.url }
                vm.prefs.edit().putString("retry_urls", org.json.JSONArray(urls).toString()).commit()
                restart()
            }
        }
    }

    /** 更新内核后重启：自动重新解析重启前失败的链接 */
    suspend fun resumeRetry() {
        val saved = vm.prefs.getString("retry_urls", "") ?: ""
        if (saved.isEmpty()) return
        vm.prefs.edit().remove("retry_urls").apply()
        val urls = runCatching { org.json.JSONArray(saved).let { a -> List(a.length()) { a.getString(it) } } }.getOrDefault(emptyList())
        if (urls.isEmpty()) return
        withContext(Dispatchers.Main) {
            vm.submitUrls(urls, quiet = true)
            vm.toast("解析内核已更新，正在重新解析刚才失败的 ${urls.size} 个链接")
        }
    }

    fun changeAutoCoreUpdate(on: Boolean) {
        autoCoreUpdate = on
        vm.prefs.edit().putBoolean("auto_core_update", on).apply()
    }

    /** 有下载在进行时不能重启（会中断） */
    val canRestart get() = DownloadRepo.tasks.none { it.active } && !vm.pan.anyActive && !AppUpdate.active

    // ------------------------------------------------------------ 软件新版本（GitHub 发布页）

    fun checkApp(manual: Boolean = true) {
        if (appCheckBusy) return
        appCheckBusy = true
        if (manual) appCheckStatus = "正在检查…"
        vm.viewModelScope.launch(Dispatchers.IO) {
            if (!vm.awaitReady { appCheckBusy = false; appCheckStatus = AppInit.ERROR }) return@launch
            val r = runCatching { PyBridge.appCheck(vm.appVersion) }
                .getOrElse { JSONObject().put("ok", false).put("error", it.message ?: "未知错误") }
            withContext(Dispatchers.Main) {
                appCheckBusy = false
                val rel = AppRelease.of(r)
                when {
                    !r.optBoolean("ok") -> if (manual) appCheckStatus = "检查失败：" + r.optString("error")
                    rel == null -> if (manual) appCheckStatus = "已经是最新版本"
                    else -> {
                        AppUpdate.onChecked(rel)
                        appRelease = rel
                        appCheckStatus = "有新版本 ${rel.version}"
                        // 启动时查到的不直接弹窗：首页顶部出现一条小提示，点开才显示更新窗口；手动检查的直接打开
                        if (manual) showAppUpdate = true
                    }
                }
            }
        }
    }

    fun skipAppVersion() {
        appRelease?.let { vm.prefs.edit().putString("skip_app_version", it.version).apply() }
        showAppUpdate = false
        appBannerHidden = true
    }

    /** 更新窗口里点了「下载并安装」「重试」。提示条关掉过的话也重新显示：下好了要从那里装 */
    fun startUpdate(rel: AppRelease) {
        appBannerHidden = false
        AppUpdate.start(rel)
    }

    /** 首页要不要显示「新版本 x.y.z · 查看」的提示条。正在下载、等 Wi-Fi 时一直显示；别的时候可以关掉（这次打开软件不再显示），
     *  还没下载的也可以跳过这个版本 */
    val appBanner: AppRelease? get() = appRelease?.takeIf {
        when (AppUpdate.phaseOf(it)) {
            AppUpdate.Phase.DOWNLOADING, AppUpdate.Phase.HELD -> true
            AppUpdate.Phase.READY, AppUpdate.Phase.FAILED -> !appBannerHidden
            AppUpdate.Phase.IDLE -> !appBannerHidden && vm.prefs.getString("skip_app_version", "") != it.version
        }
    }

    fun changeCheckAppUpdate(on: Boolean) {
        checkAppUpdate = on
        vm.prefs.edit().putBoolean("check_app_update", on).apply()
    }
}
