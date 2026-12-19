package com.videodl.app

import org.junit.Assert.*
import org.junit.Assume.assumeTrue
import org.junit.Test
import java.io.File
import java.nio.file.Files
import java.util.UUID

class VideoJobsTest {
    private val hash = "a".repeat(64)
    private val token = """[1, 42, "$hash", "$hash"]"""
    private fun isolated(run: (File, VideoJobs) -> Unit) {
        val base = kotlin.io.path.createTempDirectory().toFile()
        try { run(base, VideoJobs(base)) } finally { base.deleteRecursively() }
    }

    @Test fun removeStoppedTaskNeverReusesChangedFilesAndDropsItsWorkspace() = isolated { base, jobs ->
        val row = jobs.fresh(VideoJob(token = token))
        val work = jobs.owned(row)!!
        val running = jobs.beginAttempt(row, work)!!
        val keep = File(work, "one.mp4.part").apply { writeText("original") }
        val moved = File(base, "moved")
        val own = File(work, "audio.mp4.part").apply { writeText("partial") }
        val paused = jobs.finishAttempt(running).copy(state = TaskStatus.PAUSED, done = 15)
        jobs.write(paused)
        val stamp = keep.lastModified()
        assertTrue(keep.renameTo(moved))
        keep.writeText("personal")
        assertTrue(keep.setLastModified(stamp))
        val extra = File(work, "outside.mp4.part").apply { writeText("unrelated") }
        assertNull(jobs.beginAttempt(paused, work))
        assertTrue(extra.exists() && own.exists())
        // 工作目录在应用私有空间里，移除任务时整个删掉。目录以外的文件不动。
        assertTrue(jobs.clearWork(paused))
        assertFalse(work.exists())
        assertEquals("original", moved.readText())
    }

    @Test fun removeAfterRestartDropsTheWholeWorkspace() = isolated { base, jobs ->
        val row = jobs.fresh(VideoJob(token = token))
        val work = jobs.owned(row)!!
        val running = jobs.beginAttempt(row, work)!!
        val own = File(work, "clip/stream.part").apply { parentFile!!.mkdir(); writeText("partial") }
        val changed = File(work, "audio.mp4.part").apply { writeText("before") }
        val failed = jobs.finishAttempt(running).copy(state = TaskStatus.FAILED, done = 13)
        jobs.write(failed)
        changed.writeText("replacement")
        File(work, "mine").writeText("unlisted")
        val restart = VideoJobs(base)
        val saved = restart.load().single()
        assertNull("变动过的缓存不能续用", restart.beginAttempt(saved, work))
        assertTrue(own.exists() && changed.exists())
        assertTrue(restart.clearWork(saved))
        assertFalse("临时文件仍占空间", work.exists())
        assertFalse(work.parentFile!!.exists())
    }

    @Test fun stoppedWorkDoesNotLearnFromLaterCallbacksOrPersistPaths() = isolated { base, jobs ->
        val row = jobs.fresh(VideoJob(token = token))
        val work = jobs.owned(row)!!
        val running = jobs.beginAttempt(row, work)!!
        val part = File(work, "private-name.part").apply { writeText("bytes") }
        val paused = jobs.finishAttempt(running)
        val extra = File(work, "new").apply { writeText("user") }
        val again = jobs.finishAttempt(paused.copy(done = 5))
        jobs.write(again)
        val text = File(base, "video-jobs/${row.id}.json").readText()
        assertFalse(text.contains("private-name") || text.contains(base.name))
        val restart = VideoJobs(base)
        val saved = restart.load().single()
        assertNull(restart.beginAttempt(saved, work, checkedByDownload = true))
        assertTrue(part.exists() && extra.exists())
        assertTrue(restart.clearWork(saved))
        assertFalse(work.exists())
    }

    @Test fun restartCanContinueAndCleanUnchangedWork() = isolated { base, jobs ->
        val row = jobs.fresh(VideoJob(token = token))
        val work = jobs.owned(row)!!
        val running = jobs.beginAttempt(row, work)!!
        val part = File(work, "audio.part").apply { writeText("small") }
        val ready = File(work, "video.mp4.vdready").apply { writeText("record") }
        jobs.write(jobs.finishAttempt(running))
        val restart = VideoJobs(base)
        val again = restart.beginAttempt(restart.load().single(), work, checkedByDownload = true)!!
        assertTrue(ready.isFile && part.isFile)
        part.appendText(" addition")
        restart.write(restart.finishAttempt(again))
        val last = VideoJobs(base)
        assertTrue(last.clearWork(last.load().single()))
        assertFalse(work.exists())
    }

    @Test fun crashBeforeNextProgressDoesNotReuseOldStoppedInventory() = isolated { base, jobs ->
        val row = jobs.fresh(VideoJob(token = token))
        val work = jobs.owned(row)!!
        val running = jobs.beginAttempt(row, work)!!
        val part = File(work, "video.part").apply { writeText("old") }
        val paused = jobs.finishAttempt(running).copy(state = TaskStatus.PAUSED, done = 3)
        jobs.write(paused)
        assertNotNull(jobs.beginAttempt(paused, work))
        part.appendText("more")
        val restart = VideoJobs(base)
        val restored = restart.load().single()
        assertNull(restart.beginAttempt(restored, work))
        assertEquals("oldmore", part.readText())
        assertNotNull(restart.beginAttempt(restored, work, checkedByDownload = true))
        assertFalse("正在下载的目录不能清", restart.clearWork(restored))
        assertEquals("oldmore", part.readText())
    }

    @Test fun cancelAfterProcessWasKilledDropsTheWholeWorkspace() = isolated { base, jobs ->
        val row = jobs.fresh(VideoJob(token = token))
        val work = jobs.owned(row)!!
        jobs.beginAttempt(row, work)!!
        File(work, "video.mp4.part").writeText("partial")
        File(work, "frags/0001.ts").apply { parentFile!!.mkdir(); writeText("piece") }
        // 进程在下载中被系统停止：没有停稳后的文件清单。
        val restart = VideoJobs(base)
        val restored = restart.load().single()
        assertNull(restored.workFiles)
        assertTrue("被停止后取消任务，缓存仍留在私有目录", restart.clearWork(restored))
        assertFalse(work.exists())
        assertFalse(File(base, "video-jobs/${row.id}").exists())
        restart.forget(restored)
        assertTrue(File(base, "video-jobs").list()!!.isEmpty())
    }

    @Test fun restartAfterInterruptedSaveDropsTheOldWorkspace() = isolated { base, jobs ->
        val row = jobs.fresh(VideoJob(token = token))
        val work = jobs.owned(row)!!
        val running = jobs.beginAttempt(row, work)!!
        File(work, "merged.mp4").writeText("output")
        jobs.write(running.copy(state = TaskStatus.SAVING, done = 6))
        val restart = VideoJobs(base)
        val saved = restart.load().single()
        assertTrue(saved.pausedTask(1).needsRestart)
        val next = restart.workspace(saved, approved = true)
        assertEquals(0L, next.done)
        assertNotEquals(work, restart.owned(next))
        assertNotNull(restart.owned(next))
        assertFalse("确认从头下载后，旧目录没有任务再引用", work.exists())
    }

    @Test fun startupSweepDropsOnlyUnreferencedWorkspaces() = isolated { base, jobs ->
        val root = File(base, "video-jobs")
        // 已暂停，等着续传。同一任务下还留着更早的一个旧目录。
        val paused = jobs.fresh(VideoJob(token = token))
        val keep = jobs.owned(paused)!!
        val attempt = jobs.beginAttempt(paused, keep)!!
        File(keep, "video.part").writeText("resume me")
        jobs.write(jobs.finishAttempt(attempt).copy(state = TaskStatus.PAUSED, done = 9))
        val earlier = File(keep.parentFile, "work-${UUID.randomUUID()}").apply { mkdir() }
        File(earlier, ".job-owner").writeText(UUID.randomUUID().toString())
        File(earlier, "video.part").writeText("abandoned")
        // 下载中被系统停止。
        val killed = jobs.fresh(VideoJob(token = token))
        val running = jobs.owned(killed)!!
        jobs.beginAttempt(killed, running)!!
        File(running, "video.part").writeText("still mine")
        // 旧进度已判定不能用，任务记录不再引用旧目录。
        val rejected = jobs.fresh(VideoJob(token = token))
        val stale = jobs.owned(rejected)!!
        File(stale, "video.part").writeText("stale")
        jobs.write(rejected.withoutWork().copy(state = VideoJob.REVIEW, done = 5))
        // 任务已移除，记录已删除。
        val removed = jobs.fresh(VideoJob(token = token))
        val orphan = jobs.owned(removed)!!
        File(orphan, "a/b.part").apply { parentFile!!.mkdir(); writeText("orphan") }
        val empty = File(orphan.parentFile, "work-${UUID.randomUUID()}").apply { mkdir() }
        // 读不懂的任务记录，它名下的目录不动。
        val unknown = jobs.fresh(VideoJob(token = token))
        val unreadable = jobs.owned(unknown)!!
        File(unreadable, "video.part").writeText("future")
        File(root, "${unknown.id}.json").writeText("""{"v":2}""")
        // 不是这里建的内容。
        val unmarked = File(orphan.parentFile, "work-${UUID.randomUUID()}/mine").apply { parentFile!!.mkdir(); writeText("no marker") }
        val renamed = File(orphan.parentFile, "moved/mine").apply { parentFile!!.mkdir(); writeText("other name") }
        val loose = File(root, "notes.txt").apply { writeText("loose") }
        val beside = File(base, "dl_old_neighbor/mine").apply { parentFile!!.mkdirs(); writeText("outside") }

        // 本次运行里新建、还没来得及写进记录的目录不算遗留。
        jobs.sweep()
        assertTrue(orphan.exists() && running.exists() && keep.exists())

        val restart = VideoJobs(base)
        restart.sweep()
        assertEquals("resume me", File(keep, "video.part").readText())
        assertEquals("still mine", File(running, "video.part").readText())
        assertEquals("future", File(unreadable, "video.part").readText())
        assertFalse("同一任务下的旧目录仍占空间", earlier.exists())
        assertFalse("已判定不能用的缓存仍占空间", stale.exists())
        assertFalse(stale.parentFile!!.exists())
        assertFalse("已移除任务的缓存仍占空间", orphan.exists())
        assertFalse(empty.exists())
        assertEquals("no marker", unmarked.readText())
        assertEquals("other name", renamed.readText())
        assertEquals("loose", loose.readText())
        assertEquals("outside", beside.readText())
        // 记录都还在，暂停的任务照常续传。
        assertEquals(setOf(paused.id, killed.id, rejected.id), restart.load().map { it.id }.toSet())
        assertTrue(File(root, "${unknown.id}.json").exists())
        val saved = restart.load().first { it.id == paused.id }
        assertNotNull(restart.beginAttempt(saved, keep))
    }

    @Test fun droppingWorkspaceNeverFollowsLinks() = isolated { base, jobs ->
        val outside = File(base, "outside").apply { mkdir() }
        val personal = File(outside, "mine").apply { writeText("personal") }
        val row = jobs.fresh(VideoJob(token = token))
        val work = jobs.owned(row)!!
        val made = runCatching { Files.createSymbolicLink(File(work, "link").toPath(), outside.toPath()) }
        assumeTrue("这台电脑不能创建符号链接", made.isSuccess)
        assertTrue(jobs.clearWork(row))
        assertFalse(work.exists())
        assertEquals("personal", personal.readText())
        // 工作目录本身被换成链接：不认，也不删。
        val other = jobs.fresh(VideoJob(token = token))
        val dir = jobs.owned(other)!!
        File(outside, ".job-owner").writeText(File(dir, ".job-owner").readText())
        assertTrue(dir.deleteRecursively())
        Files.createSymbolicLink(dir.toPath(), outside.toPath())
        assertFalse(jobs.clearWork(other))
        VideoJobs(base).sweep()
        assertEquals("personal", personal.readText())
        assertTrue(File(outside, ".job-owner").exists())
    }

    @Test fun upgradeLeftoversInOldCacheFolderAreRemoved() {
        val cache = kotlin.io.path.createTempDirectory().toFile()
        try {
            File(cache, "dl/12/video.mp4.part").apply { parentFile!!.mkdirs(); writeText("2.9.0") }
            File(cache, "dl_old_1765000000000/3/audio.part").apply { parentFile!!.mkdirs(); writeText("older") }
            val update = File(cache, "update/app.apk").apply { parentFile!!.mkdirs(); writeText("apk") }
            val near = File(cache, "dlx/keep").apply { parentFile!!.mkdirs(); writeText("near") }
            val named = File(cache, "dl_old_notes").apply { writeText("file") }
            clearLegacyVideoCache(cache)
            assertFalse("2.9.0 留下的临时文件没人清", File(cache, "dl").exists())
            assertFalse(File(cache, "dl_old_1765000000000").exists())
            assertEquals("apk", update.readText())
            assertEquals("near", near.readText())
            assertEquals("file", named.readText())
            clearLegacyVideoCache(File(cache, "missing"))
        } finally {
            cache.deleteRecursively()
        }
    }

    @Test fun retryAfterAppClearedCacheStartsOverWithoutAsking() = isolated { _, jobs ->
        val row = jobs.fresh(VideoJob(token = token))
        val work = jobs.owned(row)!!
        val running = jobs.beginAttempt(row, work)!!
        File(work, "video.part").writeText("partial")
        // 下载中取消，或合并、保存失败：缓存由应用自己清掉。
        val stopped = jobs.finishAttempt(running).copy(state = TaskStatus.CANCELLED, done = 37, total = 100)
        assertTrue(jobs.clearWork(stopped))
        val cleared = stopped.withoutWork()
        val next = jobs.workspace(cleared, approved = false)
        assertEquals(0L, next.done)
        assertEquals(100L, next.total)
        assertNotNull(jobs.owned(next))
        assertNotEquals(work, jobs.owned(next))
        assertNotNull(jobs.beginAttempt(next, jobs.owned(next)!!))
    }

    @Test fun retryAfterDownloaderEmptiedItsOwnWorkspaceNeedsNoConfirmation() = isolated { base, jobs ->
        val row = jobs.fresh(VideoJob(token = token))
        val work = jobs.owned(row)!!
        val running = jobs.beginAttempt(row, work)!!
        val part = File(work, "video.part").apply { writeText("first quality") }
        // 下载器换清晰度时自己清空了目录，随后失败。停稳时目录已经是空的。
        assertTrue(part.delete())
        val failed = jobs.finishAttempt(running).copy(state = TaskStatus.FAILED, done = 37)
        jobs.write(failed)
        val again = jobs.workspace(failed, approved = false)
        assertSame(failed, again)
        assertEquals(work, jobs.owned(again))
        // 重开应用后也一样：停稳以后没有丢过内容。
        val restart = VideoJobs(base)
        val saved = restart.load().single()
        assertEquals(37L, saved.done)
        assertEquals(work, restart.owned(restart.workspace(saved, approved = false)))
        assertNotNull(restart.beginAttempt(saved, work))
        // 这一轮开始后又被系统停止：没有停稳后的清单，缓存空了仍要先问。
        val killed = VideoJobs(base).let { it to it.load().single() }
        assertNull(killed.second.workFiles)
        assertTrue(runCatching { killed.first.workspace(killed.second, approved = false) }.exceptionOrNull() is StaleWork)
    }

    @Test fun cacheLostAfterStoppingStillAsksBeforeStartingOver() = isolated { base, jobs ->
        val row = jobs.fresh(VideoJob(token = token))
        val work = jobs.owned(row)!!
        val running = jobs.beginAttempt(row, work)!!
        val part = File(work, "video.part").apply { writeText("partial") }
        jobs.write(jobs.finishAttempt(running).copy(state = TaskStatus.PAUSED, done = 37))
        val restart = VideoJobs(base)
        val saved = restart.load().single()
        assertSame(saved, restart.workspace(saved, approved = false))
        // 暂停以后缓存不见了：不能悄悄从头下。
        assertTrue(part.delete())
        assertTrue(runCatching { restart.workspace(saved, approved = false) }.exceptionOrNull() is StaleWork)
        assertTrue(work.deleteRecursively())
        assertTrue(runCatching { restart.workspace(saved, approved = false) }.exceptionOrNull() is StaleWork)
        assertTrue(runCatching { restart.workspace(saved.copy(state = VideoJob.REVIEW), approved = false) }.exceptionOrNull() is StaleWork)
        val next = restart.workspace(saved, approved = true)
        assertEquals(0L, next.done)
        assertNotEquals(work, restart.owned(next))
    }

    @Test fun restoresOnlyQueueRowsAndKeepsSeparateWorkspaces() = isolated { base, jobs ->
        val first = jobs.fresh(VideoJob(created = 1, token = token, section = 1.0 to 3.0))
            .copy(done = 37, total = 100)
        val second = jobs.fresh(VideoJob(created = 2, picked = listOf(3, 7), kind = "gallery", state = TaskStatus.FAILED))
        val started = jobs.beginAttempt(first, jobs.owned(first)!!)!!
        jobs.write(started)
        jobs.write(second)
        val a = File(jobs.owned(first), "video.part").apply { writeText("partial") }
        val b = File(jobs.owned(second), "video.part").apply { writeText("second") }
        val unknown = File(base, "dl_old_neighbor/mine").apply { parentFile!!.mkdirs(); writeText("personal") }
        val restarted = VideoJobs(base)
        assertEquals(listOf(second, started), restarted.load())
        assertEquals("partial", File(restarted.owned(first), "video.part").readText())
        val running = restarted.beginAttempt(started, a.parentFile!!, checkedByDownload = true)!!
        assertTrue(restarted.clearWork(restarted.finishAttempt(running)))
        restarted.forget(first)
        assertFalse(a.exists())
        assertEquals(listOf(second), restarted.load())
        assertEquals("second", b.readText())
        assertEquals("personal", unknown.readText())
    }

    @Test fun replacedDirectoryCannotBeReusedOrDeleted() = isolated { base, jobs ->
        val job = jobs.fresh(VideoJob())
        val work = jobs.owned(job)!!
        val original = File(work.parentFile, "moved")
        assertTrue(work.renameTo(original))
        assertTrue(work.mkdir())
        val personal = File(work, "mine").apply { writeText("private") }
        assertNull(jobs.owned(job))
        assertNull(jobs.owned(job.copy(work = "../moved")))
        jobs.clearWork(job)
        val fresh = jobs.fresh(job)
        assertNotEquals(work, jobs.owned(fresh))
        jobs.clearWork(fresh)
        VideoJobs(base).sweep()
        assertEquals("private", personal.readText())
        assertTrue(File(original, ".job-owner").exists())
    }

    @Test fun noCredentialsAndCompletedTaskOnlyReferencesHistory() = isolated { _, jobs ->
        val row = VideoJob(title = "https://example.invalid/?token=raw", token = "https://media.invalid/key",
            source = VideoJob.source("https://example.invalid/secret", "format"))
        jobs.write(row)
        val saved = jobs.load().single()
        assertEquals("", saved.title)
        assertEquals("", saved.token)
        assertFalse(saved.source.contains("secret"))
        jobs.write(row.copy(history = 3, mime = "video/mp4", title = "private-title"))
        val finished = jobs.load().single()
        assertEquals(3L, finished.history)
        assertEquals("", finished.source)
        assertEquals("", finished.title)
        assertFalse(finished.json().has("token"))
    }

    @Test fun restoredVideoNeedsManualResumeAndHasNoLiveKeyOrUpload() = isolated { _, jobs ->
        val row = VideoJob(token = token, source = VideoJob.source("v", "f"), title = "demo", tag = "HD",
            done = 40, total = 100, cover = true, burn = true)
        jobs.write(row)
        val t = jobs.load().single().pausedTask(100)
        assertEquals(TaskStatus.PAUSED, t.status)
        assertFalse(t.active || t.heldByNet || t.cloud || t.exemptNet)
        assertEquals("", t.parseKey)
        assertEquals("", t.option.choice)
        assertEquals("", t.thumbnail)
        assertTrue(t.burn && t.saveCover && t.canResume)
        assertEquals(40L, t.done)
        assertEquals(0.4f, t.progress, 0.001f)
        assertFalse(t.schedule())
        val copy = row.pausedTask(101)
        assertTrue(t.duplicates(copy))
        assertFalse(t.duplicates(row.copy(section = 1.0 to 2.0).pausedTask(102)))
        assertFalse(t.duplicates(row.copy(source = VideoJob.source("v", "g")).pausedTask(103)))
    }

    @Test fun batchCannotResumeUnknownSourceOrInterruptedSave() {
        val unknown = VideoJob().pausedTask(1)
        assertTrue(unknown.unsupported)
        assertFalse(unknown.canResume)
        assertTrue(unknown.note.isNotEmpty())
        val saving = VideoJob(token = token, state = TaskStatus.SAVING).pausedTask(2)
        assertTrue(saving.needsRestart)
        assertFalse(saving.canResume)
        assertFalse(saving.clearable)
    }

    @Test fun unknownMetadataAtSameNameMustNotBeOverwrittenOrDeleted() = isolated { base, jobs ->
        val row = VideoJob()
        jobs.write(row)
        val file = File(base, "video-jobs/${row.id}.json").apply { writeText("another file") }
        assertTrue(jobs.load().isEmpty())
        assertTrue(runCatching { jobs.write(row) }.isFailure)
        runCatching { jobs.forget(row) }
        assertEquals("another file", file.readText())
    }

    @Test fun removingBeforeRevalidationDropsTheWorkspace() = isolated { base, jobs ->
        val row = jobs.fresh(VideoJob(token = token))
        jobs.write(row)
        val work = jobs.owned(row)!!
        val partial = File(work, "video.part").apply { writeText("partial") }
        val other = File(work, "mine").apply { writeText("personal") }
        val restarted = VideoJobs(base)
        val restored = restarted.load().single()
        partial.writeText("changed")
        assertEquals(work, restarted.owned(restored))
        assertNull("没登记过的文件不能续用", restarted.beginAttempt(restored, work))
        assertTrue(partial.exists() && other.exists())
        assertTrue(restarted.clearWork(restored))
        restarted.forget(restored)
        assertTrue(restarted.load().isEmpty())
        assertFalse(work.exists())
    }

    @Test fun rejectedProgressIsNeverReusedAndItsWorkspaceIsDropped() = isolated { base, jobs ->
        val old = jobs.fresh(VideoJob(token = token)).copy(done = 37)
        val work = jobs.owned(old)!!
        val running = jobs.beginAttempt(old, work)!!
        val part = File(work, "video.part").apply { writeText("cannot verify") }
        val rejected = jobs.rejectWork(running)
        jobs.write(rejected)
        jobs.clearWork(old)
        jobs.clearWork(rejected)
        val pending = VideoJobs(base).load().single()
        assertTrue(pending.pausedTask(3).needsRestart)
        assertNull(jobs.owned(pending))
        assertEquals(37L, pending.done)
        val fresh = jobs.fresh(rejected)
        assertEquals(0L, fresh.done)
        assertNotEquals(work, jobs.owned(fresh))
        jobs.clearWork(fresh)
        assertFalse("不能再用的缓存仍占空间", part.exists() || work.exists())
    }
}
