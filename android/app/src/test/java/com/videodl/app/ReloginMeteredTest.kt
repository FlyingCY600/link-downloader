package com.videodl.app

import org.junit.Assert.*
import org.junit.Test

class ReloginMeteredTest {
    private val expired = PanTask("login", "demo", "file", "", "", 64, 20, TaskStatus.FAILED,
        "", "", 0, -1, "", needLogin = true)
    private val tasks = listOf(expired, expired.copy(id = "other", provider = "another"),
        expired.copy(id = "manual", status = TaskStatus.PAUSED), expired.copy(id = "disk", needLogin = false))

    @Test fun protectedLoginDoesNotStartFirstTransferBeforeConsent() {
        for (mode in listOf("ask", "wifi")) {
            val requests = mutableListOf<String>()
            val held = mutableListOf<String>()
            NetGuard.afterLogin("demo", tasks, known = true,
                protect = NetGuard.blocks(mode, metered = true, allowed = false),
                pause = { held += it }, resume = { requests += it })
            assertTrue("$mode 未获允许时已发送续传 $requests", requests.isEmpty())
            assertEquals(listOf("login"), held)
        }
    }

    @Test fun unknownNetworkCannotStartDownloads() {
        val held = mutableListOf<String>()
        NetGuard.afterLogin("demo", tasks, known = false, protect = false,
            pause = { held += it }, resume = { fail("网络类型未确认前不能自动续传") })
        assertEquals(listOf("login"), held)
    }

    @Test fun authorizedLoginOnlyResumesMatchingLoginFailures() {
        for ((mode, metered, approved) in listOf(Triple("ask", false, false), Triple("ask", true, true),
            Triple("continue", true, false))) {
            val requests = mutableListOf<String>()
            NetGuard.afterLogin("demo", tasks, known = true, protect = NetGuard.blocks(mode, metered, approved),
                pause = { fail("已允许的任务不应暂停") }, resume = { requests += it })
            assertEquals(listOf("login"), requests)
        }
    }

    @Test fun logoutClearsOnlyThisProvidersWaitingTasks() {
        val mine = expired.copy(id = "demo-wait", status = TaskStatus.PAUSED)
        val other = mine.copy(id = "other-wait", provider = "other")
        val ids = listOf(mine.id, other.id)
        try {
            PanEngine.tasks[mine.id] = mine
            PanEngine.tasks[other.id] = other
            NetGuard.holdForNetwork(ids) { it(true, "") }
            NetGuard.loggedOut(mine.provider)
            assertFalse(NetGuard.isHeld(mine.id))
            assertTrue(NetGuard.isHeld(other.id))
        } finally {
            NetGuard.userPausedPan(ids)
            ids.forEach { PanEngine.tasks.remove(it) }
        }
    }
}
