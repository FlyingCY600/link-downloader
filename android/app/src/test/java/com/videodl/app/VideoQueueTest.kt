package com.videodl.app

import org.junit.Assert.*
import org.junit.Test

class VideoQueueTest {
    private fun task(id: Long, status: String): DownloadTask {
        val item = VideoItem(id, "demo", 0).apply {
            options = listOf(QualityOpt("HD", "HD", "video", 100, 720, 1))
        }
        return DownloadTask(id, item, 0, false, false).apply {
            if (status == TaskStatus.RUNNING) {
                assertTrue(schedule())
                assertTrue(claim(false, DownloadCallback { _, _, _, _ -> }))
            } else this.status = status
        }
    }

    @Test fun clearFinishedKeepsPausedFailedAndActive() {
        val rows = listOf(TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.MERGING, TaskStatus.PAUSED,
            TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.DONE).mapIndexed { i, s -> task(i.toLong(), s) }
        assertEquals(listOf(TaskStatus.CANCELLED, TaskStatus.DONE), rows.filter { it.clearable }.map { it.status })
    }

    @Test fun batchPauseIgnoresFinishingCancelledAndRepeatedRequests() {
        val running = task(1, TaskStatus.RUNNING)
        val waiting = task(2, TaskStatus.QUEUED)
        val merging = task(3, TaskStatus.MERGING)
        val saving = task(4, TaskStatus.SAVING)
        val cancelling = task(5, TaskStatus.RUNNING)
        DownloadRepo.cancel(cancelling)
        val rows = listOf(running, waiting, merging, saving, cancelling)
        assertEquals(2, rows.count { DownloadRepo.pause(it) })
        assertEquals(0, rows.count { DownloadRepo.pause(it) })
        assertTrue(running.pausing && running.isCancelled)
        assertFalse(cancelling.pausing)
        assertEquals(TaskStatus.PAUSED, waiting.status)
        assertEquals(TaskStatus.MERGING, merging.status)
        assertEquals(TaskStatus.SAVING, saving.status)
        assertFalse(DownloadRepo.pause(running, byNet = true))
        assertFalse(running.heldByNet)
    }

    @Test fun blockedAndAlreadyScheduledTasksStaySingle() {
        val t = task(1, TaskStatus.QUEUED)
        assertTrue(t.schedule())
        assertTrue(DownloadRepo.pause(t))
        assertFalse(t.schedule())
        assertFalse(t.claim(false, DownloadCallback { _, _, _, _ -> }))
        t.status = TaskStatus.QUEUED
        assertFalse(t.claim(true, DownloadCallback { _, _, _, _ -> }))
        assertTrue(t.heldByNet)
        assertEquals(TaskStatus.PAUSED, t.status)
    }
}
