package com.videodl.app

import android.content.Context
import android.media.MediaScannerConnection
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import org.json.JSONArray
import org.json.JSONObject

private fun removalItems(result: JSONObject?): List<JSONObject> {
    val items = result?.optJSONArray("items") ?: return emptyList()
    return (0 until items.length()).mapNotNull { items.optJSONObject(it) }
}

internal fun removalMessage(result: JSONObject?): String {
    val kept = removalItems(result).count { it.optString("status") == "kept" && it.optString("reason") != "requested" }
    val failed = result?.optInt("failed") ?: 0
    if (kept == 0 && failed == 0) return ""
    val deleted = result?.optInt("deleted") ?: 0
    return "任务已移除。已删除 $deleted 个文件，无法核实归属而保留 $kept 个，未能删除 $failed 个。请检查保存目录。"
}

internal fun removedPaths(paths: Map<String, String>, result: JSONObject?): List<String> =
    removalItems(result).filter { it.optString("kind") == "file" }.groupBy { it.optString("id") }
        .filterValues { rows -> rows.all { it.optString("status") in listOf("deleted", "missing") } }
        .keys.mapNotNull { paths[it] }

internal class BatchRemoval {
    var waiting by mutableStateOf(false)
        private set
    var failed by mutableStateOf(false)
        private set

    fun begin(): Boolean {
        if (waiting) return false
        waiting = true
        failed = false
        return true
    }

    fun finish(error: String, commit: () -> Unit): Boolean {
        if (!waiting) return false
        waiting = false
        failed = error.isNotEmpty()
        if (!failed) commit()
        return !failed
    }
}

/** 先到的回信或任务事件只登记一次。移除后仍记住批次号，防止迟到的回信重建任务。 */
internal class PanReceipts {
    private val known = HashMap<String, Long>()

    fun claim(id: String, local: Long) {
        if (id.isNotEmpty()) known[id] = local
    }

    fun find(id: String) = known[id]

    fun missing(tasks: Collection<PanTask>, batches: List<PanBatch>): List<List<PanTask>> {
        // 增量事件可能分多次推送。重开时引擎完整列表返回每批实际剩余的数量。
        val groups = tasks.asSequence().filter { it.batchId.isNotEmpty() && it.batchId !in known }.groupBy { it.batchId }
        if (groups.isEmpty()) return emptyList()
        val registered = HashMap<String, Long>()
        for (batch in batches) for (id in batch.taskIds) registered[id] = batch.id
        return groups.values.filter { group ->
            val first = group.first()
            val local = group.firstNotNullOfOrNull { registered[it.id] }
            if (local != null) claim(first.batchId, local)
            local == null && group.size == first.batchSize
        }
    }
}

/** 页面划掉后，批次登记、流量保护、系统通知、媒体库和前台服务仍需跟进任务。 */
class PanTransfers(private val app: LinkApplication) {
    val batches = mutableStateListOf<PanBatch>()
    private val prefs = app.getSharedPreferences("pan", Context.MODE_PRIVATE)
    private val warned = HashMap<Long, Int>()
    private val scanned = HashSet<String>()
    private val receipts = PanReceipts()

    init {
        runCatching {
            val arr = JSONArray(prefs.getString("batches", "[]"))
            for (i in 0 until arr.length()) arr.getJSONObject(i).let {
                if (batches.any { b -> b.id == it.getLong("id") }) it.put("id", newBatchId())      // 旧版本存下的重复编号
                batches.add(PanBatch.from(it))
            }
        }
    }

    fun onTasks() {
        if (PanEngine.alive && PanEngine.tasksLoaded) {
            for (group in receipts.missing(PanEngine.tasks.values, batches)) {
                val t = group.first()
                val title = t.name.ifEmpty { "已加入的下载" } + if (group.size > 1) " 等 ${group.size} 个文件" else ""
                // 只有引擎快照时，不猜分享链接、账号或自动上传设置。
                Addition(t.provider, title, "", t.saveDir, "").register(group, recovered = true)
            }
        }
        checkBatches()
        NetGuard.onPanTasks()
        keepRunning()
    }

    fun scan(paths: List<String>) {
        if (paths.isNotEmpty()) runCatching { MediaScannerConnection.scanFile(app, paths.toTypedArray(), null, null) }
    }

    /** 引擎返回时原页面可能已经销毁。只保留登记这批下载需要的值。 */
    inner class Addition(private val provider: String, private val title: String, private val url: String,
                         private val dir: String, private val owner: String) {
        var batch: PanBatch? = null
            private set

        fun save(result: Any?, error: String) {
            if (error.isNotEmpty()) return
            val added = (result as? JSONObject)?.optJSONArray("added") ?: return
            if (added.length() == 0) return
            register(List(added.length()) { PanTask.from(added.getJSONObject(it)) })
        }

        internal fun register(tasks: List<PanTask>, recovered: Boolean = false) {
            val first = tasks.first()
            val ids = tasks.map { it.id }
            val local = receipts.find(first.batchId)
            val b: PanBatch
            if (local != null) {
                b = batches.firstOrNull { it.id == local } ?: return
                if (recovered || !b.confirmReceipt(provider, title, url, dir, ids)) return
            } else {
                tasks.forEach { PanEngine.tasks.putIfAbsent(it.id, it) }
                b = PanBatch(newBatchId(), provider, title, url, dir, ids, System.currentTimeMillis(), "active")
                b.awaitingReply = recovered
                receipts.claim(first.batchId, b.id)
                batches.add(b)
            }
            if (!recovered) app.cloud.flagBatch(b.id, owner)
            saveBatches()
            batch = b
            if (!recovered && b.state == TaskStatus.DONE && ids.all { PanEngine.tasks[it]?.status == TaskStatus.COMPLETED }) {
                app.cloud.batchFinished(b)
            } else if (!recovered) DownloadService.start(app)
        }
    }

    /** 引擎自己接着下的（重新打开 App 时没下完的），和重新打开时还在等 Wi-Fi 的：也要有前台服务，
     *  没有的话切到后台、锁屏就被系统停住了。回到 App 时也调一次：App 不在前面时系统不让启动 */
    fun keepRunning() {
        DownloadService.keepRunning(app)
    }

    /** 新的一批的编号。不能直接用当前时间：「全部下载」时好几批会在同一毫秒加进来，编号一样，「下载」页一打开就闪退
     * （列表不允许重复的 key），而且编号存在手机里，重开 App 还是闪退（2.7.1 及以前，GitHub #28） */
    fun newBatchId() = maxOf(System.currentTimeMillis(), (batches.maxOfOrNull { it.id } ?: 0L) + 1)

    fun saveBatches() {
        prefs.edit().putString("batches", JSONArray(batches.map { it.toJson() }).toString()).apply()
    }

    fun remove(b: PanBatch, deleteFiles: Boolean, after: (List<String>) -> Unit) {
        if (b !in batches || !b.removal.begin()) return
        val byId = if (deleteFiles) b.tasks().filter { it.filePath.isNotEmpty() }.associate { it.id to it.filePath } else emptyMap()
        var paths = emptyList<String>()
        PanEngine.call("removeMany", JSONObject().put("ids", JSONArray(b.taskIds)).put("deleteFile", deleteFiles),
            save = { response, error ->
                val result = response as? JSONObject
                val confirmed = b.removal.finish(error) {
                    paths = removedPaths(byId, result)
                    batches.remove(b)
                    app.cloud.forgetBatch(b.id)
                    saveBatches()
                    scan(paths)
                }
                if (confirmed) removalMessage(result).takeIf { it.isNotEmpty() }?.let { PanEngine.onMessage?.invoke(it) }
                if (!confirmed && error.isNotEmpty()) {
                    PanEngine.onMessage?.invoke("未能确认移除，请核对任务和文件后重试：$error")
                }
            }) { _, error ->
            if (error.isEmpty()) after(paths)
        }
    }

    fun stats(b: PanBatch): BatchStats {
        val ts = b.tasks()
        var size = 0L; var dl = 0L; var speed = 0L
        for (t in ts) {
            if (t.size > 0) size += t.size
            dl += if (t.status == TaskStatus.COMPLETED && t.size > 0) t.size else maxOf(0L, t.downloaded)
            if (t.status == TaskStatus.RUNNING) speed += t.speed
        }
        return BatchStats(ts.size, ts.count { it.status == TaskStatus.COMPLETED }, ts.count { it.status == TaskStatus.FAILED },
            ts.count { it.status == TaskStatus.RUNNING }, ts.count { it.status == TaskStatus.QUEUED }, ts.count { it.status == TaskStatus.PAUSED },
            size, dl, speed, ts.count { it.verified.isNotEmpty() }, ts.firstOrNull { it.status == TaskStatus.RUNNING && it.phase.isNotEmpty() }?.phase ?: "",
            ts.sumOf { if (it.files > 0) it.files else 1 }, ts.count { it.status == TaskStatus.PAUSED && NetGuard.isHeld(it.id) },
            failedReason(ts), b.provider in PAN_LOGIN_PROVIDERS && ts.any { it.status == TaskStatus.FAILED && it.needLogin })
    }

    /** 失败的原因：大家都一样的只说一遍；不一样的写上是哪个文件，最多列 3 个（和电脑版 failed_reason 一样） */
    private fun failedReason(ts: List<PanTask>): String {
        val by = ts.filter { it.status == TaskStatus.FAILED }.groupBy { it.error.ifEmpty { "下载失败" } }
        if (by.size < 2) return by.keys.firstOrNull().orEmpty()
        val lines = by.map { (e, l) -> "「${l[0].name}」" + (if (l.size > 1) "等 ${l.size} 个" else "") + "：$e" }
        return (lines.take(3) + if (lines.size > 3) listOf("……") else emptyList()).joinToString("\n")
    }

    private fun checkBatches() {
        if (!PanEngine.alive || !PanEngine.tasksLoaded) return
        val fresh = PanEngine.tasks.values.filter {
            it.provider == TG_PROVIDER && it.status == TaskStatus.COMPLETED && it.filePath.isNotEmpty() && scanned.add(it.id)
        }.map { it.filePath }
        scan(fresh)
        if (fresh.isNotEmpty()) PanEngine.onTasks?.invoke(fresh)
        var changed = false
        for (b in batches.toList()) {
            if (b.removal.waiting || (b.removal.failed && b.tasks().isEmpty())) continue
            // 已经写下「完成」后进程可能在云盘队列落盘前退出。任务完整才补交，不能重复发下载通知。
            if (b.state == TaskStatus.DONE && app.cloud.needsBackup(b.id)) {
                val ts = b.tasks()
                if (ts.isNotEmpty() && ts.size == b.taskIds.size && ts.all { it.status == TaskStatus.COMPLETED }) {
                    app.cloud.batchFinished(b)
                }
            }
            if (b.state != "active") continue
            val st = stats(b)
            if (st.total == 0) { batches.remove(b); changed = true; continue }      // 任务都被删了
            if (st.active > 0 || st.paused > 0) continue
            if (st.done == st.total) {
                b.state = TaskStatus.DONE
                changed = true
                val what = when (b.provider) { "telegram" -> "Telegram"; "torrent" -> "BT "; else -> "网盘" }
                PanEngine.onMessage?.invoke("✓ ${what}下载完成：${b.title}")
                Notifier.panDone(app, b.title, st.files, b.saveDir, what)
                if (st.total == b.taskIds.size) app.cloud.batchFinished(b)
            } else if (st.failed > 0 && warned[b.id] != st.failed) {
                warned[b.id] = st.failed
                PanEngine.onMessage?.invoke("${b.title}：" + (if (st.total > 1) "${st.failed} 个文件下载失败" else "下载失败") + "，可以在「下载」页重试")
            }
        }
        if (changed) saveBatches()
    }
}
