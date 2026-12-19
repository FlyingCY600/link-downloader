package com.videodl.app

import org.junit.Assert.*
import org.junit.Test

class VideoNetworkStartTest {
    private fun queued() = VideoJob(source = VideoJob.source("v", "f"), total = 100, done = 40)
        .pausedTask(100).apply {
            status = TaskStatus.QUEUED
            assertTrue(schedule())
        }

    private val callback = DownloadCallback { _, _, _, _ -> }

    @Test fun restoredBeforeNetworkReportMustNotStartOrClaimMetered() {
        for (lastMetered in listOf(false, true)) {
            val task = queued()
            assertFalse("网络未确认就放行了恢复任务", task.claimVideo(false, true, lastMetered, callback))
            assertEquals(TaskStatus.PAUSED, task.status)
            assertFalse("未确认网络却提示正在用流量", task.heldByNet)
            assertEquals(40L, task.done)
            assertTrue(task.retryWhenKnown(false))
            task.stopped()
            task.status = TaskStatus.QUEUED
            assertTrue(task.schedule())
            assertTrue(task.claimVideo(true, true, false, callback))
            assertFalse(task.waitingForNetwork)
        }
    }

    @Test fun confirmedWifiOrPermissionKeepsWorking() {
        assertTrue(queued().claimVideo(true, true, false, callback))
        assertTrue(queued().claimVideo(false, false, false, callback))
        assertTrue(queued().apply { exemptNet = true }.claimVideo(false, true, true, callback))
        val metered = queued()
        assertFalse(metered.claimVideo(true, true, true, callback))
        assertTrue(metered.heldByNet)
        assertFalse(metered.retryWhenKnown(true))
        assertTrue(metered.retryWhenKnown(false))
        val manual = queued().apply { status = TaskStatus.PAUSED }
        assertFalse(manual.retryWhenKnown(false))
        assertFalse(manual.retryWhenKnown(true))
    }

    private fun net(mode: String, metered: Boolean, allowed: Boolean = false) {
        for ((how, value) in listOf("setMode" to mode, "setMetered" to metered, "setAllowMetered" to allowed))
            NetGuard::class.java.declaredMethods.first { it.name == how }.apply { isAccessible = true }.invoke(NetGuard, value)
    }

    /** 本次运行里加入的任务（解析结果还在），已经排上队。 */
    private fun live() = VideoItem(7, "demo", 0).apply { key = "parsed"; options = listOf(QualityOpt("HD", "HD", "video", 100, 720, 1)) }
        .let { DownloadTask(7, it, 0, false, false) }.apply {
            assertTrue(parseKey.isNotEmpty())
            assertTrue(schedule())
        }

    @Test fun resumingMyOwnPauseOnMobileDataAsksLikeANewDownload() {
        try {
            for (mode in listOf("wifi", "ask")) {
                // 连着 Wi-Fi 时自己暂停。
                net(mode, metered = false)
                val task = live()
                assertTrue(DownloadRepo.pause(task))
                assertFalse(task.heldByNet)
                // 换到移动数据后点这一条的「继续」。
                net(mode, metered = true)
                assertTrue(NetGuard.blocked)
                DownloadRepo.resume(task, byUser = true)
                assertFalse("$mode：自己暂停的任务点继续，没问就用流量下载", task.exemptNet)
                assertFalse(task.claimVideo(true, true, NetGuard.blocked, callback))
                assertEquals(TaskStatus.PAUSED, task.status)
                assertTrue(task.heldByNet)
                // 已经显示「等连上 Wi-Fi」，再点「继续」才是同意用流量。
                DownloadRepo.resume(task, byUser = true)
                assertTrue(task.exemptNet)
                assertTrue(task.claimVideo(true, true, NetGuard.blocked, callback))
                assertEquals(TaskStatus.RUNNING, task.status)
            }
            // 没有流量保护时照常继续，不留下放行标记。
            net("wifi", metered = false)
            val free = live()
            assertTrue(DownloadRepo.pause(free))
            DownloadRepo.resume(free, byUser = true)
            assertFalse(free.exemptNet)
            assertTrue(free.claimVideo(true, true, NetGuard.blocked, callback))
        } finally {
            net("ask", metered = false)
        }
    }
}
