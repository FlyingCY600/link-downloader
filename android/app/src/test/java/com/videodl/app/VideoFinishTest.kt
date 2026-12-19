package com.videodl.app

import java.io.ByteArrayOutputStream
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineStart.UNDISPATCHED
import kotlinx.coroutines.delay
import kotlinx.coroutines.joinAll
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import kotlinx.coroutines.yield
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class VideoFinishTest {
    @get:Rule val folder = TemporaryFolder()

    private fun task(id: Long): DownloadTask {
        val item = VideoItem(id, "demo", 0).apply {
            options = listOf(QualityOpt("HD", "HD", "video", 100, 720, 1))
        }
        return DownloadTask(id, item, 0, false, true).apply {
            assertTrue(schedule())
            assertTrue(claim(false, DownloadCallback { _, _, _, _ -> }))
        }
    }

    @Test fun cancelWhileVerifyingGalleryNeverStartsAReplacementWrite() {
        val item = task(1).apply { status = TaskStatus.SAVING }
        val original = SavedOutput("first", "image", "jpg", 1, "original")
        item.gallery.save(1, "image", "jpg", { true }) { original }
        try {
            item.gallery.save(1, "image", "jpg", {
                DownloadRepo.cancel(item)
                false
            }) {
                fail("核对旧照片时已取消，却仍然请求创建新文件")
                original
            }
            fail("未响应取消")
        } catch (_: CancellationException) {
            assertTrue(item.isCancelled)
        }
        val other = task(2)
        assertEquals(listOf(original), other.gallery.save(1, "image", "jpg", { false }) { original })
    }

    @Test fun twoSlowLocalSavesDoNotBlockNextDownload() = runBlocking {
        val slots = VideoSlots(2)
        val finish = CompletableDeferred<Unit>()
        val saving = List(2) {
            launch(start = UNDISPATCHED) {
                slots.withPermit {
                    beforeSaving(false) { false }
                    finish.await()
                }
            }
        }
        var ran = false
        val next = launch(start = UNDISPATCHED) { slots.withPermit { beforeSaving(false) { false }; ran = true } }
        try {
            yield()
            assertTrue("两项在本地保存，第三项仍在等下载位", ran)
        } finally {
            finish.complete(Unit)
            withTimeout(1500) { saving.joinAll(); next.join() }
        }
    }

    @Test fun skipOnlyPendingAttachmentAndKeepPublishedFile() {
        val saved = folder.newFile("saved.mp4").apply { writeText("finished") }
        val next = folder.newFile("other.mp4").apply { writeText("other") }
        val source = folder.newFile("subtitle.srt").apply { writeText("subtitle") }
        val t = task(1)
        val other = task(2)
        t.beginFinishing(true)
        assertTrue(t.canSkipExtras)
        val pending = folder.newFile("pending.srt")
        val out = object : ByteArrayOutputStream() {
            override fun write(b: ByteArray, off: Int, len: Int) {
                super.write(b, off, len)
                DownloadRepo.cancel(t)
            }
        }
        val err = runCatching {
            Storage.publishPending(
                write = { Storage.copy(source, out) { t.isCancelled } },
                publish = { fail("已跳过的字幕不能发布"); 0 },
                discard = { pending.delete() })
        }.exceptionOrNull()
        assertTrue(err is CancellationException)
        assertFalse(pending.exists())
        assertEquals("finished", saved.readText())
        assertEquals("other", next.readText())
        assertEquals("subtitle", source.readText())
        assertFalse(other.isCancelled)
        assertEquals(TaskStatus.FINISHING, t.status)
        t.finishExtras(missing = true)
        assertFalse(t.canSkipExtras)
        assertTrue("跳过" in t.note)
    }

    @Test fun completedAttachmentAndHistoryCannotBeCancelled() {
        val t = task(1)
        t.beginFinishing(true)
        t.finishExtras(missing = false)
        DownloadRepo.cancel(t)
        assertFalse(t.canSkipExtras)
        assertFalse(t.isCancelled)
        assertFalse(t.cancellable)
        assertTrue(t.note.isEmpty())
    }

    @Test fun recheckNetworkBeforeEachAttachmentWithoutUndoingFinishedWrites() {
        val t = task(1)
        val saved = folder.newFile("published.mp4").apply { writeText("main") }
        val neighbor = folder.newFile("neighbor.mp4").apply { writeText("other") }
        t.beginFinishing(true)
        var blocked = true // 主文件保存时已经切到受保护网络。
        val writes = mutableListOf<String>()
        fun save(name: String, tree: Boolean = true) {
            if (t.allowExtraWrite(tree, blocked)) writes += name
        }
        save("dm.xml")
        blocked = false
        save("zh.srt")
        blocked = true
        save("en.srt")
        save("local.srt", tree = false)
        blocked = false // 开始获取封面时允许联网，封面取回后网络变化。
        assertTrue(t.allowExtraWrite(true, blocked))
        blocked = true
        save("cover.jpg")
        assertEquals(listOf("zh.srt", "local.srt"), writes)
        assertFalse(t.isCancelled)
        assertFalse(t.pausing)
        assertEquals(TaskStatus.FINISHING, t.status)
        assertEquals("main", saved.readText())
        assertEquals("other", neighbor.readText())
        t.exemptNet = true
        save("approved.jpg")
        assertEquals("approved.jpg", writes.last())
        t.finishExtras(missing = true, blocked = true)
        assertTrue("流量保护" in t.note)
        assertFalse(t.isCancelled)
        val other = task(2).apply { exemptNet = true; beginFinishing(true) }
        DownloadRepo.cancel(other)
        assertFalse(other.allowExtraWrite(true, blocked))
        assertFalse(other.allowExtraWrite(false, blocked))
    }

    @Test fun skippingOneOfTwoCoversUnblocksDownloadWithoutStoppingTheOther() = runBlocking {
        val slots = VideoSlots(2)
        val items = listOf(task(1), task(2))
        val covers = items.map { t ->
            launch(start = UNDISPATCHED) {
                slots.withPermit {
                    beforeSaving(false) { t.isCancelled }
                    t.beginFinishing(true)
                    assertTrue(beforeCover({ t.isCancelled }))
                    while (!t.isCancelled) delay(10)
                    t.finishExtras(missing = true)
                }
            }
        }
        var ran = false
        val next = launch(start = UNDISPATCHED) { slots.withPermit { ran = true } }
        try {
            assertFalse(ran)
            DownloadRepo.cancel(items[0])
            withTimeout(1500) { covers[0].join(); next.join() }
            assertTrue(ran)
            assertTrue(items[1].canSkipExtras)
            assertFalse(items[1].isCancelled)
        } finally {
            items.forEach(DownloadRepo::cancel)
            withTimeout(1500) { covers.joinAll() }
        }
    }

    @Test fun remoteStorageKeepsItsSlotAndQueuedCoverCanTimeOut() = runBlocking {
        val slots = VideoSlots(1)
        val finish = CompletableDeferred<Unit>()
        var saving = false
        slots.withPermit {
            beforeSaving(false) { false }
            val remote = launch(start = UNDISPATCHED) {
                slots.withPermit {
                    beforeSaving(true) { false }
                    saving = true
                    finish.await()
                }
            }
            try {
                assertTrue(saving)
                assertFalse(withTimeout(1500) { beforeCover({ false }, waitMs = 60) })
            } finally {
                finish.complete(Unit)
                remote.join()
            }
        }
        withTimeout(1500) { slots.withPermit { assertTrue(beforeCover({ false })) } }
    }
}
