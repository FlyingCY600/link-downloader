package com.videodl.app

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class CoreInfoTest {
    private fun info(active: Boolean, downloaded: String, warning: String = "") = coreInfoOf(JSONObject()
        .put("version", if (active) "2" else "1").put("bundled", "1")
        .put("active", active).put("downloaded", downloaded).put("error", warning))

    @Test fun failedUpdateIsNotARequestedReset() {
        val fallback = info(false, "", "已自动回到内置版")
        assertEquals("yt-dlp 1", fallback.label)
        assertEquals("已自动回到内置版", fallback.warning)
        assertFalse(fallback.pending)
        assertTrue(info(false, "3", fallback.warning).pending)
        assertFalse(info(false, "").pending)
    }

    @Test fun activeAndPendingAreIndependent() {
        val installed = info(true, "2")
        assertEquals("yt-dlp 2（已在线更新）", installed.label)
        assertFalse(installed.pending)
        assertTrue(info(true, "3").pending)
        val reset = info(true, "")
        assertTrue(reset.active)
        assertTrue(reset.pending)
        assertEquals("", reset.warning)
    }
}
