package com.videodl.app

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class PanFeedbackTest {
    @Test fun reportsKeptAndFailed() {
        val items = JSONArray()
        fun add(id: String, status: String, reason: String = "") {
            items.put(JSONObject().put("id", id).put("kind", "file").put("status", status).put("reason", reason))
        }
        add("a", "deleted")
        add("b", "kept", "requested")
        add("c", "kept", "changed")
        add("d", "failed")
        val result = JSONObject().put("items", items).put("kept", 2).put("failed", 1).put("deleted", 1)
        val text = removalMessage(result)
        assertTrue(text.contains("保留 1") && text.contains("未能删除 1"))
        assertEquals(listOf("A"), removedPaths(mapOf("a" to "A", "c" to "C", "d" to "D"), result))
        assertEquals("", removalMessage(null))
    }

    @Test fun startupAndRestartNotice() {
        val ready = JSONObject().put("loginWarning", "登录提示")
            .put("cleanup", JSONObject().put("pending", 2).put("retained", 3))
        val warning = engineWarning(ready)
        assertTrue(warning.contains("登录提示") && warning.contains("待清理 2") && warning.contains("保留 3"))
        assertEquals("保留", PanTask.from(JSONObject().put("notice", "保留")).notice)
    }
}
