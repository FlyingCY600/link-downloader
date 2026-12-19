package com.videodl.app

import android.system.Os
import android.system.OsConstants
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.io.IOException
import java.nio.file.FileVisitResult
import java.nio.file.Files
import java.nio.file.LinkOption
import java.nio.file.Path
import java.nio.file.SimpleFileVisitor
import java.nio.file.StandardCopyOption
import java.nio.file.attribute.BasicFileAttributes
import java.security.MessageDigest
import java.util.UUID
import java.util.concurrent.TimeUnit

internal fun DownloadTask.duplicates(other: DownloadTask): Boolean =
    (active || status == TaskStatus.PAUSED && !unsupported) &&
        (source.isNotEmpty() && source == other.source || card === other.card && option.choice == other.option.choice) &&
        section == other.section && pick == other.pick && burn == other.burn

internal fun DownloadTask.newJob() = VideoJob(source = source, title = title, platform = platform, kind = option.kind,
    tag = option.tag, duration = duration, section = section, picked = pick, imageCount = imageCount,
    burn = burn, cover = saveCover, total = total)

internal fun VideoJob.pausedTask(nextId: Long): DownloadTask {
    val item = VideoItem(nextId, "", 0).also {
        it.platform = platform
        it.title = title.ifBlank { "待恢复的下载" }
        it.duration = duration
        it.options = listOf(QualityOpt(tag, tag, kind, total, 0, 0))
    }
    return DownloadTask(nextId, item, 0, burn, cover, section).also {
        it.job = this
        it.source = source
        it.status = TaskStatus.PAUSED
        it.pick = picked
        it.imageCount = imageCount
        it.done = done
        it.total = total
        it.progress = if (total > 0) (done.toFloat() / total).coerceIn(0f, 1f) else 0f
        it.unsupported = token.isEmpty()
        it.needsRestart = state == TaskStatus.SAVING || state == TaskStatus.FINISHING || state == VideoJob.REVIEW
        it.note = when {
            it.unsupported -> "无法核实原链接，请重新解析后下载。"
            state == VideoJob.REVIEW -> "原来的缓存无法安全续用，请确认是否从头下载。"
            it.needsRestart -> "上次正在保存，可能已有文件。请先检查，再决定是否重新下载。"
            state == TaskStatus.FAILED -> "上次下载失败，继续时会联网核对来源和已下载内容，可能额外消耗流量。"
            else -> "继续时会联网核对来源、清晰度和已下载内容，可能额外消耗流量。"
        }
    }
}

/** 快照不保存解析结果、临时链接、登录信息、云盘账号或文件路径。完成项只引用原下载历史。 */
internal data class VideoJob(
    val id: String = UUID.randomUUID().toString(),
    val created: Long = System.currentTimeMillis(),
    val token: String = "",
    val source: String = "",
    val title: String = "",
    val platform: String = "",
    val kind: String = "video",
    val tag: String = "",
    val duration: Double = 0.0,
    val section: Pair<Double, Double>? = null,
    val picked: List<Int>? = null,
    val imageCount: Int = 0,
    val burn: Boolean = false,
    val cover: Boolean = false,
    val done: Long = 0,
    val total: Long = 0,
    val state: String = TaskStatus.PAUSED,
    val work: String = "",
    val identity: String = "",
    val workFiles: Set<String>? = null,
    val history: Long = 0,
    val mime: String = "",
) {
    fun json(): JSONObject {
        val row = JSONObject().put("v", 1).put("id", id).put("created", created)
        if (history > 0) return row.put("history", history).put("mime", mime)
        return row.put("token", safeToken(token)).put("source", source)
            .put("title", display(title)).put("platform", display(platform)).put("kind", kind).put("tag", display(tag))
            .put("duration", duration).put("from", section?.first).put("to", section?.second)
            .put("picked", picked?.let { JSONArray(it) }).put("images", imageCount)
            .put("burn", burn).put("cover", cover).put("done", done).put("total", total)
            .put("state", state).put("work", work).put("identity", identity)
            .put("workFiles", workFiles?.let { JSONArray(it.toList()) })
    }

    /** 缓存已由应用清掉，任务不再引用原来的工作目录，进度从零算。之后重试或继续直接用新目录。 */
    fun withoutWork() = copy(work = "", identity = "", workFiles = null, done = 0)

    companion object {
        const val REVIEW = "review"
        private val privateText = Regex("""(?i)(://|www\.|cookie\s*[:=]|authorization\s*[:=]|(?:token|secret|signature|password)=)""")
        private fun display(s: String) = if (privateText.containsMatchIn(s)) "" else s.take(512)
        // 只允许解析记录行号与两个摘要。Python 将来若换格式，旧客户端也不能落盘网址和请求头。
        private val resumeFormat = Regex("""\[\s*1,\s*[1-9][0-9]{0,18},\s*"[a-f0-9]{64}",\s*"[a-f0-9]{64}"\s*]""")
        private fun safeToken(s: String) = s.takeIf { it.length <= 4096 && resumeFormat.matches(it) }.orEmpty()

        fun source(videoKey: String, choice: String): String {
            if (videoKey.isEmpty() || choice.isEmpty()) return ""
            val bytes = MessageDigest.getInstance("SHA-256").digest("$videoKey\u0000$choice".toByteArray())
            return bytes.joinToString("") { (it.toInt() and 255).toString(16).padStart(2, '0') }
        }

        fun parse(row: JSONObject): VideoJob {
            require(row.getInt("v") == 1)
            val id = row.getString("id")
            val created = row.getLong("created")
            val history = row.optLong("history")
            if (history > 0) return VideoJob(id, created, history = history, mime = row.getString("mime"))
            val picks = row.optJSONArray("picked")?.let { list ->
                List(list.length()) { list.getInt(it).also { n -> require(n > 0) } }
            }
            val section = if (row.has("from")) row.getDouble("from") to row.getDouble("to") else null
            if (section != null) require(section.first >= 0 && section.second > section.first)
            val files = row.optJSONArray("workFiles")?.let { list ->
                List(list.length()) { list.getString(it).also { s -> require(s.length == 64) } }.toSet()
            }
            return VideoJob(id, created, safeToken(row.optString("token")), row.optString("source"),
                row.optString("title"), row.optString("platform"), row.getString("kind"), row.optString("tag"),
                row.optDouble("duration", 0.0), section, picks, row.optInt("images"), row.optBoolean("burn"),
                row.optBoolean("cover"), row.getLong("done").coerceAtLeast(0), row.getLong("total").coerceAtLeast(0),
                row.getString("state"), row.optString("work"), row.optString("identity"), files)
        }
    }
}

/** 旧缓存不能直接续用，要等用户确认后从头下载。 */
internal class StaleWork(message: String) : Exception(message)

/**
 * 只有本任务新建并仍能核对目录身份的工作区才允许续写或清理。所有操作在同一后台队列串行执行。
 * 工作区在应用私有空间里，只放下载缓存。任务取消、移除或改用新目录后，核对归属无误就整个删掉。
 */
internal class VideoJobs(base: File) {
    private val root = File(base, "video-jobs")
    // 只有实际交给下载器的这轮执行能登记文件。进度更新、取消和移除不能重新登记。
    private val active = mutableMapOf<String, String>()
    // 本次运行里新建的工作区。记录可能还没写盘，启动清扫不把它们当成遗留。
    private val created = mutableSetOf<String>()

    private fun uuid(value: String) = runCatching { UUID.fromString(value).toString() == value }.getOrDefault(false)
    private fun folder(dir: File) = Files.isDirectory(dir.toPath(), LinkOption.NOFOLLOW_LINKS)

    private fun file(id: String): File {
        require(uuid(id))
        check((folder(root) || root.mkdir()) && folder(root))
        return File(root, "$id.json")
    }

    private fun read(f: File): VideoJob? {
        if (f.extension != "json" || !uuid(f.nameWithoutExtension) ||
            !Files.isRegularFile(f.toPath(), LinkOption.NOFOLLOW_LINKS) || f.length() !in 1..MAX_ROW) return null
        return runCatching { VideoJob.parse(JSONObject(f.readText())) }.getOrNull()?.takeIf { it.id == f.nameWithoutExtension }
    }

    fun load(): List<VideoJob> {
        if (!folder(root)) return emptyList()
        return root.listFiles().orEmpty().mapNotNull(::read).sortedByDescending { it.created }
    }

    private fun checkedFile(job: VideoJob): File {
        val dest = file(job.id)
        if (Files.exists(dest.toPath(), LinkOption.NOFOLLOW_LINKS))
            check(read(dest)?.created == job.created) { "任务文件已被更换，已保留原件" }
        return dest
    }

    fun write(job: VideoJob) {
        val dest = checkedFile(job)
        val bytes = job.json().toString().toByteArray()
        require(bytes.size <= MAX_ROW)
        val tmp = File.createTempFile("job-", ".tmp", root)
        try {
            FileOutputStream(tmp).use { it.write(bytes); it.fd.sync() }
            Files.move(tmp.toPath(), dest.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
        } finally {
            tmp.delete()
        }
    }

    private fun identity(f: File): String {
        val attrs = Files.readAttributes(f.toPath(), BasicFileAttributes::class.java, LinkOption.NOFOLLOW_LINKS)
        check(attrs.isDirectory)
        val marker = File(f, OWNER)
        check(Files.isRegularFile(marker.toPath(), LinkOption.NOFOLLOW_LINKS) && marker.length() == 36L)
        val stamp = marker.readText()
        check(uuid(stamp))
        return "${attrs.fileKey() ?: ""}/$stamp"
    }

    fun fresh(job: VideoJob): VideoJob {
        val dir = File(checkedFile(job).parentFile, job.id)
        // 换新目录以后，旧目录没有任务再引用。
        runCatching { clearWork(job) }
        check((folder(dir) || dir.mkdir()) && folder(dir))
        val work = UUID.randomUUID().toString()
        val target = File(dir, "work-$work")
        check(target.mkdir())
        created += work
        File(target, OWNER).writeText(UUID.randomUUID().toString())
        return job.copy(work = work, identity = identity(target), workFiles = emptySet(), done = 0, state = TaskStatus.PAUSED)
    }

    /** 选出这一轮要用的工作目录。旧缓存不能直接续用时抛 [StaleWork]，用户确认从头下载后带 approved 再来。 */
    fun workspace(saved: VideoJob, approved: Boolean): VideoJob {
        if (saved.state == VideoJob.REVIEW && !approved) throw StaleWork("请确认是否从头下载。")
        // 用户已确认重下时，连重新解析也只把新目录交给下载器。
        val prior = if (approved) null else owned(saved)
        if (prior == null && saved.work.isNotEmpty() && !approved)
            throw StaleWork("原来的缓存已移动或被更换，无法接着下载。")
        // 下载器停稳时目录就是空的（比如换清晰度时自己清过），之后没有丢过内容，不用再确认。
        val emptied = prior != null && saved.workFiles?.isEmpty() == true
        if (!approved && saved.done > 0 && !emptied && (prior == null || !hasData(prior)))
            throw StaleWork("原来的缓存已不在，需要从头下载。")
        return if (prior != null) saved else fresh(saved)
    }

    fun owned(job: VideoJob): File? {
        if (!uuid(job.work) || !uuid(job.id) || !folder(root)) return null
        val dir = File(root, job.id)
        if (!folder(dir)) return null
        val target = File(dir, "work-${job.work}")
        return target.takeIf { runCatching { identity(it) == job.identity }.getOrDefault(false) }
    }

    /** 摘要绑定相对路径、文件身份、长度和纳秒修改时间。快照里不写文件名或网址。 */
    private fun stamp(work: File, file: File): String? {
        var parent = file.parentFile
        while (parent != work) {
            if (parent == null || !folder(parent)) return null
            parent = parent.parentFile
        }
        val path = file.toPath()
        val a = Files.readAttributes(path, BasicFileAttributes::class.java, LinkOption.NOFOLLOW_LINKS)
        if (!a.isDirectory && !a.isRegularFile) return null
        // Android 上即使 Java 没给 fileKey，也能从 lstat 取得设备号、文件号和链接数。
        val stat = runCatching { Os.lstat(file.path) }.getOrNull()
        val key = if (stat != null) {
            if (stat.st_ino == 0L) return null
            if (a.isDirectory) {
                if (!OsConstants.S_ISDIR(stat.st_mode)) return null
                "${stat.st_dev}/${stat.st_ino}"
            } else {
                if (!OsConstants.S_ISREG(stat.st_mode) || stat.st_nlink != 1L || a.size() != stat.st_size) return null
                "${stat.st_dev}/${stat.st_ino}/${stat.st_ctim.tv_sec}/${stat.st_ctim.tv_nsec}"
            }
        } else a.fileKey()?.toString() ?: run {
            // 普通 JVM 也不给文件号时只核对小文件的全文和创建时间，大文件保留。
            if (a.isDirectory) a.creationTime().toString() else {
                if (a.size() > 1024 * 1024) return null
                val data = Files.newInputStream(path, LinkOption.NOFOLLOW_LINKS).use { it.readBytes() }
                "${a.creationTime()}/${MessageDigest.getInstance("SHA-256").digest(data).contentToString()}"
            }
        }
        // 处理子文件会改变父目录的时间。目录只核对身份，最后只能删除空目录。
        val value = if (a.isDirectory) "d/$key" else "f/$key/${a.size()}/${a.lastModifiedTime().to(TimeUnit.NANOSECONDS)}"
        return VideoJob.source(file.relativeTo(work).invariantSeparatorsPath, value)
    }

    private fun members(work: File): List<File> = Files.walk(work.toPath()).use { paths ->
        paths.iterator().asSequence().map { it.toFile() }.filter { it != work && it != File(work, OWNER) }
            .take(MAX_MEMBERS + 1).toList().also { require(it.size <= MAX_MEMBERS) }
    }

    fun beginAttempt(job: VideoJob, work: File, checkedByDownload: Boolean = false): VideoJob? {
        if (owned(job) != work) return null
        val known = job.workFiles
        if (known == null) {
            // 上次进程在写文件时中断，没有停稳后的清单，必须先经 Python 核对。
            if (!checkedByDownload && hasData(work)) return null
        } else if (!runCatching {
                val files = members(work)
                files.size == known.size && files.all { stamp(work, it) in known }
            }.getOrDefault(false)) return null
        // 交给下载器之前落盘。即使还没上报第一次进度就被系统停止，也不会再使用旧清单。
        val running = job.copy(workFiles = null, state = TaskStatus.RUNNING)
        write(running)
        active[job.id] = job.identity
        return running
    }

    /** 必须在下载器停稳、暂停或失败状态对外可见之前调用一次。 */
    fun finishAttempt(job: VideoJob): VideoJob {
        if (active[job.id] != job.identity) return job
        active.remove(job.id)
        val work = owned(job) ?: return job
        val files = runCatching { members(work).mapNotNull { stamp(work, it) }.toSet() }.getOrNull()
        return job.copy(workFiles = files)
    }

    /** 下载器又校验了实际内容，发现旧进度不能信。下载器已停，立即断开并删掉旧目录，后续只能用新目录从头下。 */
    fun rejectWork(job: VideoJob): VideoJob {
        active.remove(job.id)
        runCatching { clearWork(job) }
        return job.copy(work = "", identity = "", workFiles = null, state = VideoJob.REVIEW)
    }

    /**
     * 任务取消、移除或改用新目录：整个删掉它的工作区。
     * 返回 false 表示正在下载、归属核对不上或没删干净，目录原样保留，调用方需提示。
     */
    fun clearWork(job: VideoJob): Boolean {
        if (job.work.isEmpty()) return true
        if (active.containsKey(job.id) || !uuid(job.work) || !uuid(job.id)) return false
        val target = File(File(root, job.id), "work-${job.work}")
        if (!Files.exists(target.toPath(), LinkOption.NOFOLLOW_LINKS)) return true
        val work = owned(job) ?: return false
        return drop(work)
    }

    /** 归属标记最后删。中途被打断时，下次启动还能认出这个目录接着清。 */
    private fun drop(work: File): Boolean {
        val marker = File(work, OWNER).toPath()
        emptyTree(work.toPath(), keep = marker)
        if (hasData(work)) return false
        return runCatching {
            Files.deleteIfExists(marker)
            Files.delete(work.toPath())
            work.parentFile?.delete() // 仅空目录
        }.isSuccess
    }

    /**
     * 启动时清一次没有任务记录引用的工作区：进程被停止、任务已移除或已改用新目录后留下的，不会再被用到。
     * 只认这里建的「任务号/work-编号」真实目录，并且带归属标记或本身是空的。读不懂的记录名下的目录不动。
     */
    fun sweep(): Int {
        if (!folder(root)) return 0
        var dropped = 0
        for (dir in root.listFiles().orEmpty()) {
            val id = dir.name
            if (!uuid(id) || !folder(dir) || active.containsKey(id)) continue
            val record = File(root, "$id.json")
            val row = read(record)
            if (row == null && Files.exists(record.toPath(), LinkOption.NOFOLLOW_LINKS)) continue
            for (work in dir.listFiles().orEmpty()) {
                val name = work.name.removePrefix("work-")
                if (name == work.name || !uuid(name) || name == row?.work || name in created || !folder(work)) continue
                val gone = if (runCatching { identity(work) }.isSuccess) drop(work) else !hasData(work) && work.delete()
                if (gone) dropped++
            }
            dir.delete() // 仅空目录
        }
        return dropped
    }

    fun forget(job: VideoJob) {
        active.remove(job.id)
        Files.deleteIfExists(checkedFile(job).toPath())
    }

    fun hasData(work: File) = work.list()?.any { it != OWNER } != false

    private companion object {
        const val MAX_ROW = 65536L
        const val MAX_MEMBERS = 768 // 为任务基本信息留足空间
        const val OWNER = ".job-owner"
    }
}

/** 删掉目录里的全部内容，不跟随链接。个别文件删不掉时继续删其余的。 */
private fun emptyTree(top: Path, keep: Path? = null) {
    runCatching {
        Files.walkFileTree(top, object : SimpleFileVisitor<Path>() {
            override fun visitFile(file: Path, attrs: BasicFileAttributes): FileVisitResult {
                if (file != keep) runCatching { Files.delete(file) }
                return FileVisitResult.CONTINUE
            }

            override fun visitFileFailed(file: Path, exc: IOException) = FileVisitResult.CONTINUE

            override fun postVisitDirectory(dir: Path, exc: IOException?): FileVisitResult {
                if (dir != top) runCatching { Files.delete(dir) }
                return FileVisitResult.CONTINUE
            }
        })
    }
}

/**
 * 2.9.0 及更早的版本把视频的临时文件放在缓存目录的 dl 里，每次启动清一次（清之前改名为 dl_old_时间）。
 * 现在不再用这个位置，升级后留下的照旧清掉。
 */
internal fun clearLegacyVideoCache(cache: File) {
    val old = Regex("dl(_old_[0-9]+)?")
    for (dir in cache.listFiles().orEmpty()) {
        if (!old.matches(dir.name) || !Files.isDirectory(dir.toPath(), LinkOption.NOFOLLOW_LINKS)) continue
        emptyTree(dir.toPath())
        runCatching { Files.delete(dir.toPath()) }
    }
}
