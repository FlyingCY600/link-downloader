package com.videodl.app

import android.app.Application
import android.content.Context
import android.os.Environment
import android.os.Handler
import android.os.SystemClock
import android.os.Looper
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import android.util.Log
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.security.KeyStore
import java.security.SecureRandom
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicLong
import javax.crypto.AEADBadTagException
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec
import kotlin.concurrent.thread

internal fun engineWarning(data: JSONObject): String {
    val cleanup = data.optJSONObject("cleanup")
    val pending = cleanup?.optInt("pending") ?: 0
    val kept = cleanup?.optInt("retained") ?: 0
    val message = if (pending > 0 || kept > 0) "网盘临时转存待清理 $pending 项，累计保留 $kept 项。请在网盘核对。" else ""
    return listOf(data.optString("loginWarning"), message).filter { it.isNotBlank() }.joinToString("  ")
}

/** 网盘引擎里的一个下载任务（一个文件）。status：queued / running / paused / completed / failed */
/** files：任务里有几个文件（BT 种子把勾选的文件合成一个任务）；0 = 就是一个文件 */
data class PanTask(val id: String, val provider: String, val name: String, val saveDir: String, val filePath: String,
                   val size: Long, val downloaded: Long, val status: String, val phase: String, val error: String,
                   val speed: Long, val eta: Long, val verified: String, val files: Int = 0,
                   val needLogin: Boolean = false,          // 失败是因为没登录、登录失效
                   val outputs: String? = null,             // 完成时引擎给的文件清单
                   val retryAt: Long = 0, val code: String = "", val notice: String = "",
                   val batchId: String = "", val batchSize: Int = 0) {
    val active get() = status == TaskStatus.RUNNING || status == TaskStatus.QUEUED

    companion object {
        fun from(o: JSONObject) = PanTask(o.optString("id"), o.optString("provider"), o.optString("name"),
            o.optString("saveDir"), o.optString("filePath"), o.optLong("size", -1), o.optLong("downloaded"),
            o.optString("status"), o.optString("phase"), o.optString("error"), o.optLong("speed"), o.optLong("eta", -1),
            o.optString("verified"), o.optInt("files"),
            EngineError.taskLogin(o.optString("code"), o.optBoolean("needLogin")),
            o.optJSONArray("outputs")?.toString(), o.optLong("retryAt"), o.optString("code"), o.optString("notice"),
            o.optString("batchId"), o.optInt("batchSize"))
    }
}

/**
 * 网盘下载引擎：和电脑版是同一个 Go 程序（源码在项目根目录的 pan/），编译成 libpanengine.so 随 App 安装。
 * App 启动它，通过标准输入 / 输出一行一个 JSON 通信（协议见 pan/cmd/pan-engine/main.go）。
 * 负责百度网盘、夸克网盘、123云盘、Mega、PikPak 的分享解析、扫码登录和多连接下载；文件直接写进「下载/链接解析下载器/网盘」。
 * 数据（任务列表、加密的账号）在 App 私有目录 files/pan，加密密钥由 Android Keystore 保管。
 */
object PanEngine {
    private const val TAG = "pan-engine"

    var alive by mutableStateOf(false)
        private set
    var error by mutableStateOf("")
        private set
    /** 任务 ID → 任务（界面直接读，变化时自动刷新） */
    val tasks = mutableStateMapOf<String, PanTask>()
    var totalSpeed by mutableLongStateOf(0L)
        private set
    var settings by mutableStateOf(JSONObject())
        private set
    /** 已经拿到完整的任务列表（启动后最早的零星变化不算） */
    var tasksLoaded by mutableStateOf(false)
        private set

    var onTasks: ((List<String>) -> Unit)? = null
    var onCaptcha: (() -> Unit)? = null
    var onAddProgress: ((JSONObject) -> Unit)? = null
    /** 读取大文件夹的进度：第一次带着第一页（先显示出来），之后只有读到的条数 */
    var onListProgress: ((JSONObject) -> Unit)? = null
    /** Telegram 频道「全部扫描」的进度：{sessionId, kind, loaded, total} */
    var onTgScanProgress: ((JSONObject) -> Unit)? = null
    var onReady: (() -> Unit)? = null
    private var loginWarning = ""

    // 文件只会备份一次。引擎在后台就绪时保留这条提示，交给下一个页面。
    fun takeLoginWarning(): String = loginWarning.also { loginWarning = "" }

    val activeCount get() = tasks.values.count { it.active }
    /** 断网、服务器忙失败了的，引擎等几秒到一分钟自己再试（一共 3 次） */
    val retrying get() = tasks.values.any { it.status == TaskStatus.FAILED && it.retryAt > 0 }

    fun updateSettings(o: JSONObject) { settings = o }

    private val main = Handler(Looper.getMainLooper())
    private val ids = AtomicLong(1)
    private class Pending(val pipe: EnginePipe?, val reply: EngineReply, val expiry: Runnable)
    // 超时或清卡后的漏单由任务快照中的批次编号恢复，不保留过期的上传或界面回调。
    private val callbacks = ConcurrentHashMap<Long, Pending>()
    var onMessage: ((String) -> Unit)? = null
    private var screen: Any? = null

    fun attach(token: Any) {
        screen?.let { detach(it) }
        screen = token
    }

    fun detach(token: Any) {
        if (token !== screen) return
        screen = null
        onMessage = null
        onTasks = null
        onCaptcha = null
        onAddProgress = null
        onListProgress = null
        onTgScanProgress = null
        onReady = null
        callbacks.values.forEach { it.reply.detach() }
    }

    private fun tasksChanged() {
        (appCtx as? LinkApplication)?.transfers?.onTasks()
    }

    internal var listFailed by mutableStateOf(false)
        private set
    private var proc: Process? = null
    @Volatile private var writer: EnginePipe? = null
    private var appCtx: Application? = null
    private var stopping = false
    private val restarts = EngineRestarts()
    private var generation = 0L

    /** 网盘文件保存在「下载/链接解析下载器/网盘」（按网盘分子文件夹，里面按分享的目录结构）。 */
    fun downloadRoot(): File =
        File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS), "${Storage.FOLDER}/网盘")

    @Synchronized
    fun start(ctx: Application) {
        if (proc != null) return
        generation++
        error = ""
        appCtx = ctx
        val exe = File(ctx.applicationInfo.nativeLibraryDir, "libpanengine.so")
        if (!exe.exists()) { fail("找不到网盘解析组件"); return }
        val data = File(ctx.filesDir, "pan").apply { mkdirs() }
        val key = runCatching { PanKey.get(ctx) }.getOrElse {
            fail("无法读取网盘登录密钥，已停止启动网盘组件，请稍后重试")
            return
        }
        val ver = runCatching { ctx.packageManager.getPackageInfo(ctx.packageName, 0).versionName }.getOrNull() ?: ""
        val pb = ProcessBuilder(exe.path, "-data", data.path, "-download", downloadRoot().path, "-app-version", ver)
        pb.environment()["PAN_ENGINE_KEY"] = key
        val (p, pipe) = try {
            startEngineProcess(pb, data)
        } catch (e: Exception) {
            fail("网盘解析组件启动失败：${e.message}")
            return
        }
        proc = p
        writer = pipe
        stopping = false
        thread(name = "pan-out", isDaemon = true) { readOut(p, pipe) }
        thread(name = "pan-log", isDaemon = true) {
            runCatching { p.errorStream.bufferedReader().forEachLine { Log.i(TAG, CrashLog.engine(it)) } }
        }
    }

    /** 让引擎保存进度后退出（一般用不到：App 进程结束时引擎读到输入结束也会自己保存退出）。 */
    fun stop() {
        stopping = true
        call("shutdown")
        writer?.finish()
    }

    private fun fail(msg: String) {
        alive = false
        error = msg
        tasksLoaded = false
        tasks.clear()
        totalSpeed = 0
        if (proc == null) onMessage?.invoke(msg)
        Log.w(TAG, msg)
    }

    // ---------------------------------------------------------------- 请求
    /** 发请求时锁定所属进程，退出、超时、正常返回只能有一处取走回调。 */
    fun call(method: String, params: JSONObject? = null, save: ((Any?, String) -> Unit)? = null,
             cb: ((Any?, EngineError) -> Unit)? = null): Long {
        val id = ids.getAndIncrement()
        val pipe = writer
        val timeout = engineTimeout(method)
        val waiting = cb != null || save != null
        if (waiting) {
            val expiry = Runnable {
                val request = take(id) ?: return@Runnable
                if (request.pipe === writer) interrupt(id)
                deliver(request, null, "网盘解析组件没有响应，请先核对任务列表再重试")
            }
            callbacks[id] = Pending(pipe, EngineReply(save, cb), expiry)
            main.postDelayed(expiry, timeout)
        }
        if (pipe == null) {
            if (waiting) main.post { take(id)?.let { deliver(it, null, error.ifEmpty { "网盘解析组件没有运行" }) } }
            return id
        }
        // 旧设备可能在写入超时后才真正把内容送到引擎。只限制接单时间，不限制后续执行。
        val line = JSONObject().put("id", id).put("method", method).put("params", params ?: JSONObject())
            .put("sendBy", System.currentTimeMillis() + engineWriteTimeout(timeout)).toString() + "\n"
        // 写管道也可能等很久。这里不能捕获 cb，否则清除登记后仍然留着旧页面。
        pipe.send(line, timeout, {
            writer === pipe && (!waiting || callbacks.containsKey(id))
        }) {
            main.post {
                val request = take(id)
                if (request != null) {
                    deliver(request, null, "未能确认指令是否送达，请先核对网盘任务状态")
                } else if (!waiting && writer === pipe && !stopping) {
                    onMessage?.invoke("网盘指令发送失败，请核对任务状态后重试")
                }
            }
        }
        // 识别链接可以从后台发起，登记回调的同时原进程可能已退出。
        if (writer !== pipe) main.post { take(id)?.let { deliver(it, null, "网盘解析组件已退出") } }
        return id
    }

    private fun take(id: Long): Pending? = callbacks.remove(id)?.also { main.removeCallbacks(it.expiry) }

    private fun deliver(request: Pending, result: Any?, error: String) = deliver(request.reply, result, error)

    private fun deliver(reply: EngineReply, result: Any?, error: String, code: String = "") {
        runCatching { reply.deliver(result, error, code) }.onFailure { Log.w(TAG, "回调出错 " + it.javaClass.simpleName) }
    }

    /** 在后台线程里等结果。超时或中断时也要取掉回调。 */
    fun callBlocking(method: String, params: JSONObject? = null, timeoutMs: Long = 3000): Pair<Any?, String> {
        val latch = CountDownLatch(1)
        var res: Any? = null
        var err = "网盘解析组件没有响应"
        val id = call(method, params, save = { r, e -> res = r; err = e; latch.countDown() })
        try {
            if (latch.await(timeoutMs, TimeUnit.MILLISECONDS)) return res to err
        } finally {
            if (latch.count != 0L) cancel(id)
        }
        return null to "网盘解析组件没有响应"
    }

    fun cancel(requestId: Long) {
        val request = take(requestId) ?: return
        if (request.pipe === writer) interrupt(requestId)
    }

    /** 停止扫描频道时仍要拿回已经读到的结果。 */
    fun interrupt(requestId: Long) {
        val pipe = writer ?: return
        val line = JSONObject().put("id", 0).put("method", "cancel").put("params", JSONObject().put("request", requestId)).toString() + "\n"
        // 主动停止频道扫描时给引擎留出返回已扫结果的时间。即使取消已写入但无人读，
        // 也不能让卡片按扫描自身的一小时超时一直显示“正在停止”。
        if (callbacks[requestId]?.pipe === pipe) main.postDelayed({
            if (callbacks[requestId]?.pipe === pipe) take(requestId)?.let {
                deliver(it, null, "未能确认扫描是否停止，请稍后再试")
            }
        }, 10_000L)
        pipe.send(line, 5000L, { writer === pipe }) {
            main.post {
                if (writer === pipe && !stopping) {
                    val pending = take(requestId)
                    if (pending != null) deliver(pending, null, "取消指令发送失败，请核对任务状态")
                    else onMessage?.invoke("未能确认取消，请核对网盘任务状态")
                }
            }
        }
    }

    /** 识别文字里的网盘分享链接（含提取码）。在后台线程调用。 */
    fun detect(text: String): List<JSONObject> {
        if (!alive) return emptyList()
        val (r, e) = callBlocking("detect", JSONObject().put("text", text))
        if (e.isNotEmpty() || r !is JSONObject) return emptyList()
        val arr = r.optJSONArray("shares") ?: return emptyList()
        return List(arr.length()) { arr.getJSONObject(it) }
    }

    // ---------------------------------------------------------------- 读取（后台线程 → 界面线程）
    private fun readOut(p: Process, pipe: EnginePipe) {
        try {
            p.inputStream.bufferedReader(Charsets.UTF_8).forEachLine { line ->
                val msg = runCatching { JSONObject(line) }.getOrNull() ?: return@forEachLine
                main.post {
                    if (proc === p && !stopping) {
                        runCatching { dispatch(msg) }.onFailure { Log.w(TAG, "引擎消息异常 " + it.javaClass.simpleName) }
                    }
                }
            }
        } catch (_: Exception) {
            Log.w(TAG, "读取网盘解析组件输出失败")
        } finally {
            // 输出管道已断，即使进程仍在等输入，也要通知界面。关闭输入让引擎按正常路径存盘。
            pipe.close()
            val code = runCatching { if (p.waitFor(2, TimeUnit.SECONDS)) p.exitValue() else -1 }.getOrDefault(-1)
            main.post { onExit(p, code) }
        }
    }

    private fun task(o: JSONObject?): PanTask? {
        if (o == null || (o.opt("id") as? String).isNullOrBlank()) return null
        return PanTask.from(o).takeIf { it.status in setOf(TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.PAUSED, TaskStatus.COMPLETED, TaskStatus.FAILED) }
    }

    private fun requestTasks(retries: Int = 2) {
        val current = proc
        listFailed = false
        call("listTasks", null, save = { r, e ->
            if (proc !== current || !alive || stopping) return@call
            val list = (r as? JSONArray)?.let { a -> List(a.length()) { task(a.optJSONObject(it)) } }
            if (e.isNotEmpty() || list == null || null in list) {
                if (retries > 0) requestTasks(retries - 1) else {
                    listFailed = true
                    onMessage?.invoke("网盘任务列表读取失败，请重新打开软件或再试一次")
                }
                return@call
            }
            // 完整列表通过检查后才能清空旧表，避免把坏数据当成用户删掉了任务。
            tasks.clear()
            for (item in list.filterNotNull()) tasks[item.id] = item
            tasksLoaded = true
            tasksChanged()
        })
    }

    /** 再次粘贴、点原有的重试或登录时使用，不增加自动重启次数。 */
    fun retryIfNeeded() {
        if (alive && listFailed) requestTasks()
        if (proc == null && !stopping && error.isNotEmpty()) {
            restarts.reset()
            appCtx?.let { start(it) }
        }
    }

    private fun dispatch(msg: JSONObject) {
        val id = msg.optLong("id", 0)
        if (id != 0L) {
            val reply = take(id)?.reply ?: return
            deliver(reply, if (msg.isNull("result")) null else msg.opt("result"), msg.optString("error"), msg.optString("code"))
            return
        }
        val data = msg.opt("data")
        when (msg.optString("event")) {
            "ready" -> {
                alive = true
                error = ""
                restarts.ready(SystemClock.elapsedRealtime())
                tasksLoaded = false
                (data as? JSONObject)?.optJSONObject("settings")?.let { settings = it }
                requestTasks()
                (data as? JSONObject)?.let { engineWarning(it) }?.takeIf { it.isNotBlank() }?.let { loginWarning = it }
                onReady?.invoke()
            }
            "tasks" -> {
                val o = data as? JSONObject ?: return
                o.optJSONArray("updated")?.let { arr ->
                    for (i in 0 until arr.length()) {
                        var t = task(arr.optJSONObject(i)) ?: continue
                        val old = tasks[t.id]
                        if (old != null && t.status == TaskStatus.RUNNING && t.speed == 0L) t = t.copy(speed = old.speed)
                        tasks[t.id] = t
                    }
                }
                o.optJSONArray("removed")?.let { arr -> for (i in 0 until arr.length()) (arr.opt(i) as? String)?.let { tasks.remove(it) } }
                tasksChanged()
            }
            "progress" -> {
                val o = data as? JSONObject ?: return
                totalSpeed = o.optLong("totalSpeed")
                val running = HashSet<String>()
                o.optJSONArray("items")?.let { arr ->
                    for (i in 0 until arr.length()) {
                        val it = arr.optJSONObject(i) ?: continue
                        val t = tasks[it.optString("id")] ?: continue
                        running.add(t.id)
                        tasks[t.id] = t.copy(downloaded = it.optLong("downloaded", t.downloaded), size = it.optLong("size", t.size),
                            speed = it.optLong("speed"), eta = it.optLong("eta", -1), phase = it.optString("phase", t.phase))
                    }
                }
                for (t in tasks.values.toList()) if (t.id !in running && t.speed != 0L) tasks[t.id] = t.copy(speed = 0)
            }
            "addProgress" -> (data as? JSONObject)?.let { onAddProgress?.invoke(it) }
            "listProgress" -> (data as? JSONObject)?.let { onListProgress?.invoke(it) }
            "tgScanProgress" -> (data as? JSONObject)?.let { onTgScanProgress?.invoke(it) }
            "captcha" -> onCaptcha?.invoke()
            "fatal" -> fail(data?.toString() ?: "网盘解析组件出错")
        }
    }

    private fun onExit(p: Process, code: Int) {
        if (p !== proc) return
        alive = false
        tasksLoaded = false
        tasks.clear()
        totalSpeed = 0
        val closed = writer
        writer = null
        closed?.close()
        proc = null
        for ((id, request) in callbacks) {
            if (request.pipe === closed) take(id)?.let { deliver(it, null, "网盘解析组件已退出") }
        }
        if (stopping) return
        appCtx?.let { ctx -> thread(name = "pan-crash", isDaemon = true) { CrashLog.save(ctx.filesDir, exit = code) } }
        if (error.isEmpty()) error = "网盘解析组件意外退出（$code）"
        Log.w(TAG, error)
        if (restarts.retry(SystemClock.elapsedRealtime())) {
            val previous = generation
            main.postDelayed({
                if (!stopping && generation == previous) appCtx?.let { start(it) }
            }, 1500)
        } else {
            onMessage?.invoke("$error，请重新粘贴链接或点重试")
        }
    }
}

/** 收到 ready 还可能马上崩溃。和电脑一样，连续正常运行一分钟才清零。 */
internal class EngineRestarts {
    private var since: Long? = null
    private var count = 0

    fun ready(now: Long) { if (since == null) since = now }
    fun reset() { since = null; count = 0 }

    fun retry(now: Long): Boolean {
        if (since?.let { now - it >= 60_000L } == true) reset()
        since = null
        if (count >= 3) return false
        count++
        return true
    }
}

/** 网盘账号的加密密钥：随机生成，用 Android Keystore 里的密钥加密后存在 App 私有的设置里。 */
object PanKey {
    private const val ALIAS = "pan_engine_key"

    private var saveFailed = false

    /** 暂时取不到、系统服务异常、数据不完整都不能盖掉旧密钥。只有认证标签不匹配才换新。 */
    internal fun resolve(stored: String?, decrypt: (String) -> ByteArray, create: () -> ByteArray): ByteArray {
        if (stored == null) return create()
        return try {
            decrypt(stored).also { check(it.size == 32) }
        } catch (_: AEADBadTagException) {
            create()
        }
    }

    @Synchronized
    fun get(ctx: Context): String {
        // commit 失败也可能改了内存里的设置，重启前不要把这份当成已存好。
        check(!saveFailed)
        val prefs = ctx.getSharedPreferences("pan", Context.MODE_PRIVATE)
        val saved = prefs.getString("key", null)
        val ks = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        val wrap = (ks.getKey(ALIAS, null) as? SecretKey) ?: run {
            check(saved == null && !ks.containsAlias(ALIAS))
            KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore").apply {
                init(KeyGenParameterSpec.Builder(ALIAS, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
                    .setBlockModes(KeyProperties.BLOCK_MODE_GCM).setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                    .setKeySize(256).build())
            }.generateKey()
        }
        val key = resolve(saved, { stored ->
            val blob = Base64.decode(stored, Base64.NO_WRAP)
            check(blob.size == 12 + 32 + 16)
            val c = Cipher.getInstance("AES/GCM/NoPadding")
            c.init(Cipher.DECRYPT_MODE, wrap, GCMParameterSpec(128, blob, 0, 12))
            c.doFinal(blob, 12, blob.size - 12)
        }, {
            val raw = ByteArray(32).also { SecureRandom().nextBytes(it) }
            val c = Cipher.getInstance("AES/GCM/NoPadding")
            c.init(Cipher.ENCRYPT_MODE, wrap)
            val blob = c.iv + c.doFinal(raw)
            val edit = prefs.edit().putString("key", Base64.encodeToString(blob, Base64.NO_WRAP))
            if (saved != null) edit.putString("broken-" + java.util.UUID.randomUUID(), saved)
            saveFailed = true
            check(edit.commit())
            saveFailed = false
            raw
        })
        return key.joinToString("") { "%02x".format(it) }
    }
}
