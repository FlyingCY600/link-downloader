package com.videodl.app

import org.junit.Assert.*
import org.junit.Test
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.io.OutputStream
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

class EnginePipeTest {
    @Test fun closeScreenWhileSavingTasks() {
        val events = mutableListOf<String>()
        val old = EngineReply({ r, _ -> events.add("saved $r") }, { _, _ -> events.add("old") })
        val next = EngineReply(null) { _, _ -> events.add("next") }
        old.detach()
        old.deliver("task1", "")
        next.deliver(null, "error")
        assertEquals(listOf("saved task1", "next"), events)
    }

    @Test fun failedServiceStartStillReleasesUi() {
        var released = false
        val result = EngineReply({ _, _ -> throw IllegalStateException("service") }) { _, _ -> released = true }
        runCatching { result.deliver("saved", "") }
        assertTrue(released)
    }

    @Test fun writeDeadlineIsNotTheOperationDeadline() {
        assertEquals(3000L, engineWriteTimeout(engineTimeout("detect")))
        assertEquals(5000L, engineWriteTimeout(engineTimeout("tgScan")))
        assertEquals(5000L, engineWriteTimeout(engineTimeout("addShareTasks")))
        assertEquals(900_000L, engineTimeout("addShareTasks"))
    }

    @Test fun timeouts() {
        assertEquals(3000L, engineTimeout("detect"))
        assertEquals(3000L, engineTimeout("tgDetect"))
        assertEquals(15_000L, engineTimeout("listTasks"))
        assertEquals(3600_000L, engineTimeout("tgScan"))
        assertEquals(90_000L, engineTimeout("other"))
    }

    @Test fun backpressureAndDeadlines() {
        var now = 0L
        val blocked = CountDownLatch(1)
        val resume = CountDownLatch(1)
        val expired = CountDownLatch(1)
        val closed = CountDownLatch(1)
        val owner = Thread.currentThread()
        val actual = ByteArrayOutputStream()
        val target = object : OutputStream() {
            override fun write(b: Int) {
                check(Thread.currentThread() !== owner)
                blocked.countDown()
                check(resume.await(5, TimeUnit.SECONDS))
                actual.write(b)
            }
            override fun close() { closed.countDown() }
        }
        val pipe = EnginePipe(target) { now }
        val errors = mutableListOf<String>()
        try {
            pipe.send("first", 100, { true }) { errors += "first" }
            assertTrue(blocked.await(5, TimeUnit.SECONDS))
            pipe.send("too late", 50, { true }) { expired.countDown() }
            pipe.send("canceled", 100, { false }) { errors += "canceled" }
            pipe.send("last", 100, { true }) { errors += "last" }
            pipe.finish()
            now = 75
            resume.countDown()
            assertTrue(expired.await(5, TimeUnit.SECONDS))
            assertTrue(closed.await(5, TimeUnit.SECONDS))
            assertEquals("firstlast", actual.toString())
            assertEquals(emptyList<String>(), errors)
        } finally {
            resume.countDown()
            pipe.close()
        }
    }

    @Test fun blockedWriterDoesNotHideExpiredCommands() {
        val entered = CountDownLatch(1)
        val resume = CountDownLatch(1)
        val results = java.util.concurrent.ConcurrentLinkedQueue<String>()
        val expired = CountDownLatch(2)
        val closed = CountDownLatch(1)
        val sent = ByteArrayOutputStream()
        val pipe = EnginePipe(object : OutputStream() {
            override fun write(b: Int) {
                entered.countDown()
                check(resume.await(5, TimeUnit.SECONDS))
                sent.write(b)
            }
            override fun close() { closed.countDown() }
        }) { System.nanoTime() / 1_000_000 }
        try {
            pipe.send("a", 120, { true }) { results.add("a"); expired.countDown() }
            assertTrue(entered.await(2, TimeUnit.SECONDS))
            pipe.send("b", 120, { true }) { results.add("b"); expired.countDown() }
            assertTrue("引擎不读时也应按时收到发送失败", expired.await(1, TimeUnit.SECONDS))
            resume.countDown()
            pipe.send("c", 2000, { true }) { results.add("c") }
            pipe.finish()
            assertTrue(closed.await(2, TimeUnit.SECONDS))
            assertEquals(listOf("a","b"), results.sorted())
            assertEquals("ac", sent.toString())
        } finally {
            resume.countDown()
            pipe.close()
        }
    }

    @Test fun partialRequestIsDiscardedAndNextLineStillWorks() {
        val output = ByteArrayOutputStream()
        val blocked = CountDownLatch(1)
        val failed = CountDownLatch(1)
        val closed = CountDownLatch(1)
        val ready = java.util.concurrent.atomic.AtomicBoolean(false)
        val errors = java.util.concurrent.atomic.AtomicInteger()
        val pipe = EnginePipe(object : EngineInput {
            override fun write(bytes: ByteArray, offset: Int, length: Int): Int {
                if (!ready.get() && output.size() > 0) return 0
                val n = if (ready.get()) length else minOf(length, 8)
                output.write(bytes, offset, n)
                return n
            }
            override fun awaitSpace(ms: Int) {
                blocked.countDown()
                Thread.sleep(ms.toLong())
            }
            override fun close() { closed.countDown() }
        }) { System.nanoTime() / 1_000_000 }
        try {
            pipe.send("{\"id\":1,\"v\":\"" + "a".repeat(9000) + "\"}\n", 350, { true }) {
                errors.incrementAndGet()
                failed.countDown()
            }
            assertTrue(blocked.await(2, TimeUnit.SECONDS))
            assertTrue(failed.await(2, TimeUnit.SECONDS))
            ready.set(true)
            pipe.send("{\"id\":2}\n", 2000, { true }) { errors.incrementAndGet() }
            pipe.finish()
            assertTrue(closed.await(2, TimeUnit.SECONDS))
            assertEquals(1, errors.get())
            assertEquals("{\"id\":1,!\n{\"id\":2}\n", output.toString())
        } finally { pipe.close() }
    }

    @Test fun failedProtectionDoesNotCountAsPaused() {
        val id = "still-running"
        val other = "held"
        try {
            NetGuard.holdForNetwork(listOf(other)) { it(true, "") }
            NetGuard.holdForNetwork(listOf(id)) { it(null, "send failed") }
            assertFalse("暂停指令失败后，下一次检查必须还能发暂停", NetGuard.isHeld(id))
            assertTrue(NetGuard.isHeld(other))
        } finally {
            NetGuard.userPausedPan(listOf(id, other))
        }
    }

    @Test fun failedAndClosedPipe() {
        val errors = CountDownLatch(2)
        val pipe = EnginePipe(object : OutputStream() {
            override fun write(b: Int) { throw IOException() }
        }) { 1 }
        pipe.send("x", 100, { true }) { errors.countDown() }
        pipe.finish()
        pipe.send("y", 100, { true }) { errors.countDown() }
        assertTrue(errors.await(5, TimeUnit.SECONDS))
    }
}
