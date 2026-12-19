package com.videodl.app

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class PanLoginCheckTest {
    @Test fun stageLoginOnlyBlocksDrivesThatRequireLogin() {
        val warning = JSONObject().put("text", "登录已失效").put("login", true).put("warn", true)
        for (provider in listOf("baidu", "quark", "pikpak")) {
            val s = PanShare(1L, JSONObject().put("provider", provider), 0)
            s.setStage(warning)
            assertTrue(s.stageLogin && s.stageWarn)
            assertEquals(provider, provider != "pikpak", s.stageBlocked)
            s.setStage(JSONObject().put("text", "还有空间"))
            assertFalse(s.stageLogin || s.stageWarn || s.stageBlocked)
            s.setStage(warning)
            s.setStage(null)
            assertTrue(s.stage.isEmpty())
            assertFalse(s.stageBlocked)
        }
    }

    @Test fun keepLoginWhenCheckFailsAndAllowRecovery() {
        fun reply(provider: String, expired: Boolean) = JSONObject().put("provider", provider)
            .put("loggedIn", true).put("checked", true).put("expired", expired)
        val saved = PanAccount.from(reply("quark", false))
        for (failed in listOf(null, JSONObject(), reply("baidu", true))) {
            assertEquals(saved.copy(offline = true), saved.afterCheck(failed))
        }
        val expired = saved.afterCheck(reply("quark", true))
        assertTrue(expired.expired && expired.loggedIn && !expired.offline)
        assertTrue(expired.afterCheck(null).expired)
        assertEquals(saved, expired.afterCheck(reply("quark", false)))
    }
}
