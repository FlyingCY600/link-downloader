package com.videodl.app

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class PanReceiptsTest {
    private fun task(id: String, batch: String, size: Int = 2) = PanTask.from(JSONObject()
        .put("id", id).put("provider", "telegram").put("name", "sample")
        .put("status", TaskStatus.PAUSED).put("batchId", batch).put("batchSize", size))

    @Test fun droppedReplyAndRestart() {
        val first = task("a", "a")
        val second = task("b", "a")
        val unrelated = task("c", "c", 1)
        val legacy = task("old", "", 0)
        val all = listOf(first, second, unrelated, legacy)
        val receipts = PanReceipts()
        assertTrue(receipts.missing(listOf(first, legacy), emptyList()).isEmpty())
        assertEquals(listOf(listOf(first, second), listOf(unrelated)), receipts.missing(all, emptyList()))
        receipts.claim("a", 10)
        receipts.claim("c", 11)
        assertEquals(10L, receipts.find("a"))
        // 回信或任务事件又来了一次，甚至中间用户已主动移除列表里的批次。
        assertTrue(receipts.missing(all, emptyList()).isEmpty())
        val saved = PanBatch(10, "telegram", "sample", "", "", listOf("a", "b"), 0, "active")
        val restart = PanReceipts()
        assertEquals(listOf(listOf(unrelated)), restart.missing(all, listOf(saved)))
        assertEquals(10L, restart.find("a"))
        val remaining = second.copy(batchSize = 1)
        assertEquals(listOf(listOf(remaining)), PanReceipts().missing(listOf(remaining), emptyList()))
    }

    @Test fun validReplyCompletesOnlyItsOriginalBatchOnce() {
        val b = PanBatch(1, "telegram", "file", "", "out/sub", listOf("b", "a"), 0, "active")
        b.awaitingReply = true
        fun confirm(ids: List<String>) = b.confirmReceipt("telegram", "title", "sample", "out", ids)
        assertFalse(confirm(listOf("a", "c")))
        assertTrue(confirm(listOf("a", "b")))
        assertEquals(listOf("title", "sample", "out"), listOf(b.title, b.url, b.saveDir))
        assertEquals(listOf("a", "b"), b.taskIds)
        assertFalse(confirm(b.taskIds))
        val restored = PanBatch.from(b.toJson())
        assertEquals("sample", restored.url)
        assertFalse(restored.confirmReceipt("telegram", "late", "", "", restored.taskIds))
    }
}
