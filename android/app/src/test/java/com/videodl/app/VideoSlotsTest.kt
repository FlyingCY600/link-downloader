package com.videodl.app

import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineStart.UNDISPATCHED
import kotlinx.coroutines.joinAll
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import kotlinx.coroutines.yield
import org.junit.Assert.*
import org.junit.Test

class VideoSlotsTest {
    @Test fun thirdDownloadStartsWhileTwoAreMerging() = checkOverlap(2)
    @Test fun fourthDownloadStartsWhileThreeAreMerging() = checkOverlap(3)

    private fun checkOverlap(limit: Int) = runBlocking {
        val slots = VideoSlots(limit)
        val downloaded = CompletableDeferred<Unit>()
        val merged = CompletableDeferred<Unit>()
        var merging = 0
        var next = false
        val first = List(limit) {
            launch(start = UNDISPATCHED) {
                slots.withPermit {
                    downloaded.await()
                    merge({ false }, false) {
                        merging++
                        merged.await()
                    }
                }
            }
        }
        val following = launch(start = UNDISPATCHED) { slots.withPermit { next = true } }
        yield()
        assertFalse("还在下载，不应提前放行", next)
        downloaded.complete(Unit)
        repeat(3) { yield() }
        assertEquals(limit, merging)
        assertTrue("合并没结束时就应开始下一项", next)
        merged.complete(Unit)
        first.joinAll()
        following.join()
    }

    @Test fun cancellationPauseOrErrorKeepsNetworkSlotUntilDownloadStops() = runBlocking {
        val slots = VideoSlots(1)
        for (stopped in listOf(true, false)) {
            val cleanup = CompletableDeferred<Unit>()
            var next = false
            val first = launch(start = UNDISPATCHED) {
                slots.withPermit {
                    try {
                        if (!stopped) error("下载失败")
                        // 取消或暂停恰好赶在两条流下载结束后。
                        merge({ stopped }, false) { fail("不能再开始合并") }
                    } catch (e: Exception) {
                        assertEquals(stopped, e is CancellationException)
                        cleanup.await()
                    }
                }
            }
            val following = launch(start = UNDISPATCHED) { slots.withPermit { next = true } }
            yield()
            assertFalse(next)
            cleanup.complete(Unit)
            withTimeout(1500) { joinAll(first, following) }
            assertTrue(next)
        }
    }

    @Test fun localWorkAndPendingFilesAreBounded() = runBlocking {
        val slots = VideoSlots(2)
        val merged = CompletableDeferred<Unit>()
        var started = 0
        var merging = 0
        val workers = List(20) {
            launch(start = UNDISPATCHED) {
                slots.withPermit {
                    started++
                    merge({ false }, false) {
                        merging++
                        merged.await()
                        merging--
                    }
                }
            }
        }
        yield()
        assertEquals(2, merging)
        assertTrue(started <= 4)
        merged.complete(Unit)
        withTimeout(1500) { workers.joinAll() }
        assertEquals(20, started)
    }

    @Test fun networkAfterMergeMustWaitForAFreeDownloadSlot() = runBlocking {
        val slots = VideoSlots(1)
        val merged = CompletableDeferred<Unit>()
        val downloaded = CompletableDeferred<Unit>()
        var second = false
        var cover = false
        val first = launch(start = UNDISPATCHED) {
            slots.withPermit {
                merge({ false }, true) { merged.await() }
                cover = true
            }
        }
        val following = launch(start = UNDISPATCHED) {
            slots.withPermit {
                second = true
                downloaded.await()
            }
        }
        assertTrue(second)
        merged.complete(Unit)
        yield()
        assertFalse(cover)
        downloaded.complete(Unit)
        withTimeout(1500) { joinAll(first, following) }
        assertTrue(cover)
    }

    @Test fun cancelledWaitAndFailedMergeDoNotLeakPermits() = runBlocking {
        val slots = VideoSlots(1)
        val merged = CompletableDeferred<Unit>()
        var stopped = false
        var ran = false
        val first = launch(start = UNDISPATCHED) {
            slots.withPermit { merge({ false }, false) { merged.await() } }
        }
        val waiting = launch(start = UNDISPATCHED) {
            slots.withPermit { merge({ stopped }, false) { ran = true } }
        }
        stopped = true
        withTimeout(1500) { waiting.join() }
        assertTrue(waiting.isCancelled)
        assertFalse(ran)
        merged.complete(Unit)
        first.join()
        withTimeout(1500) {
            val failed = runCatching { slots.withPermit { merge({ false }, false) { error("合并失败") } } }
            assertEquals("合并失败", failed.exceptionOrNull()?.message)
            slots.withPermit { merge({ false }, true) { ran = true } }
            assertTrue(ran)
        }
    }

    @Test fun cancelWhileWaitingToDownloadExtrasDoesNotStealTheNextSlot() = runBlocking {
        val slots = VideoSlots(1)
        val merged = CompletableDeferred<Unit>()
        val downloaded = CompletableDeferred<Unit>()
        var stopped = false
        var cover = false
        val first = launch(start = UNDISPATCHED) {
            slots.withPermit {
                merge({ stopped }, true) { merged.await() }
                cover = true
            }
        }
        val second = launch(start = UNDISPATCHED) { slots.withPermit { downloaded.await() } }
        merged.complete(Unit)
        yield()
        stopped = true
        withTimeout(1500) { first.join() }
        assertTrue(first.isCancelled)
        assertFalse(cover)
        var next = false
        val third = launch(start = UNDISPATCHED) { slots.withPermit { next = true } }
        assertFalse(next)
        downloaded.complete(Unit)
        withTimeout(1500) { joinAll(second, third) }
        assertTrue(next)
    }
}
