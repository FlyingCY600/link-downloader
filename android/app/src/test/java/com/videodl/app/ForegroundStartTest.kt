package com.videodl.app

import android.content.ComponentName
import android.content.ContextWrapper
import android.content.Intent
import org.junit.Assert.*
import org.junit.Test

class ForegroundStartTest {
    private class Background : ContextWrapper(null) {
        var attempts = 0
        var denial: RuntimeException? = null
        override fun startService(service: Intent): ComponentName {
            attempts++
            denial?.let { throw it }
            return ComponentName("test", "DownloadService")
        }
        override fun startForegroundService(service: Intent) = startService(service)
    }

    @Test fun backgroundDenialDoesNotAbortVideoQueue() {
        val ctx = Background()
        for (denial in listOf(IllegalStateException(), SecurityException())) {
            ctx.denial = denial
            DownloadService.start(ctx)
        }
        ctx.denial = null
        DownloadService.start(ctx)
        assertEquals(3, ctx.attempts)
    }

    @Test fun returningToForegroundOnlyRetriesForLiveWork() {
        val ctx = Background()
        DownloadService.keepRunning(ctx)
        assertEquals(0, ctx.attempts)
        val item = VideoItem(1, "demo", 0).apply {
            options = listOf(QualityOpt("HD", "HD", "video", 100, 720, 1))
        }
        val task = DownloadTask(1, item, 0, false, false)
        DownloadRepo.tasks.add(task)
        try {
            ctx.denial = IllegalStateException()
            DownloadService.start(ctx)
            ctx.denial = null
            DownloadService.keepRunning(ctx)
            assertEquals(2, ctx.attempts)
            for (idle in listOf(TaskStatus.PAUSED, TaskStatus.CANCELLED, TaskStatus.DONE, TaskStatus.FAILED)) {
                task.status = idle
                DownloadService.keepRunning(ctx)
            }
            assertEquals(2, ctx.attempts)
            task.status = TaskStatus.PAUSED
            task.heldByNet = true
            DownloadService.keepRunning(ctx)
            assertEquals(3, ctx.attempts)
        } finally {
            DownloadRepo.tasks.remove(task)
        }
    }
}
