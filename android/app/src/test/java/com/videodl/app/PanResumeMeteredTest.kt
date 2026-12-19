package com.videodl.app

import org.junit.Assert.*
import org.junit.Test

/** 网盘、种子、Telegram 任务（都走网盘引擎）自己暂停后，在移动数据下点「继续」。 */
class PanResumeMeteredTest {
    private val mine = PanTask("mine", "demo", "file", "", "", 64, 20, TaskStatus.PAUSED, "", "", 0, -1, "")
    private val ids = listOf("mine", "waiting", "failed")

    private fun net(mode: String, metered: Boolean, allowed: Boolean = false) {
        for ((how, value) in listOf("setMode" to mode, "setMetered" to metered, "setAllowMetered" to allowed))
            NetGuard::class.java.declaredMethods.first { it.name == how }.apply { isAccessible = true }.invoke(NetGuard, value)
    }

    @Suppress("UNCHECKED_CAST")
    private fun exempt() = NetGuard::class.java.getDeclaredField("exemptPan").apply { isAccessible = true }.get(NetGuard) as Set<String>

    private fun scene() {
        PanEngine.tasks["mine"] = mine                                              // 连着 Wi-Fi 时自己暂停的
        PanEngine.tasks["waiting"] = mine.copy(id = "waiting")                       // 流量保护暂停的，卡片写着等 Wi-Fi
        PanEngine.tasks["failed"] = mine.copy(id = "failed", status = TaskStatus.FAILED)
        NetGuard.holdForNetwork(listOf("waiting")) { it(true, "") }
    }

    private fun clean() {
        NetGuard.loggedOut("demo")                                                   // 清掉这几个任务的等待和放行记录
        ids.forEach { PanEngine.tasks.remove(it) }
    }

    @Test fun resumingMyOwnPauseOnMobileDataWaitsLikeANewDownload() {
        try {
            for (mode in listOf("wifi", "ask")) {
                net(mode, metered = false)
                scene()
                net(mode, metered = true)
                assertTrue(NetGuard.blocked)
                // 一起点继续：等 Wi-Fi 的那个算同意用流量；失败的交给引擎重试，开始后和新下载一样被拦下；
                // 自己暂停的不发给引擎，改成等 Wi-Fi。
                assertEquals("$mode：自己暂停的任务没问就用流量继续", listOf("waiting", "failed"), NetGuard.userResumedPan(ids))
                assertTrue("$mode：自己暂停的任务应显示等 Wi-Fi", NetGuard.isHeld("mine"))
                assertFalse(NetGuard.isHeld("waiting"))
                assertEquals("$mode：只有已经显示等 Wi-Fi 的才算同意", setOf("waiting"), exempt().intersect(ids.toSet()))
                // 已经显示「等连上 Wi-Fi」，再点「继续」才是同意用流量。
                assertEquals(listOf("mine"), NetGuard.userResumedPan(listOf("mine")))
                assertFalse(NetGuard.isHeld("mine"))
                assertTrue("mine" in exempt())
                clean()
            }
            // 没有流量保护时照常继续，不留下等待或放行记录。
            net("wifi", metered = false)
            scene()
            assertEquals(ids, NetGuard.userResumedPan(ids))
            assertFalse(ids.any { NetGuard.isHeld(it) })
            assertTrue(exempt().intersect(ids.toSet()).isEmpty())
            // 设置成「继续下载」时用流量也不拦。
            net("continue", metered = true)
            assertEquals(ids, NetGuard.userResumedPan(ids))
            assertFalse(ids.any { NetGuard.isHeld(it) })
        } finally {
            clean()
            net("ask", metered = false)
        }
    }
}
