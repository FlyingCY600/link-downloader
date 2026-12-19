package com.videodl.app

import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.ByteArrayInputStream
import java.io.File
import java.io.IOException
import java.io.InputStream
import kotlin.coroutines.CoroutineContext

class TorrentImportTest {
    @get:Rule val cache = TemporaryFolder()
    private val picked = mutableListOf<File>()
    private val dir get() = cache.root
    private val limit = 32      // 缩小上限，用几十个字节验证边界
    private var inode = 1L      // 电脑的安卓接口是空壳。只替代 lstat，实际读写、改名和删除都用临时目录。

    private suspend fun read(size: Long? = null, open: () -> InputStream) {
        importTorrent(dir, "same", size, open, limit, Dispatchers.Unconfined, { 1L to inode }) { picked += File(it) }
    }

    @Test fun knownOversizeNeverOpensOrWrites() = runBlocking {
        var opened = false
        val result = runCatching { read(Long.MAX_VALUE) { opened = true; byteArrayOf(1).inputStream() } }
        assertFalse(opened)
        assertTrue(result.exceptionOrNull() is TorrentTooLarge)
        assertTrue(picked.isEmpty() && dir.list()!!.isEmpty())
    }

    @Test fun unknownOrUnderreportedSizeReadsOnlyOneExtraByte() = runBlocking {
        for (size in listOf(null, -1L, 1L, limit.toLong())) {
            val input = ByteArray(limit * 5).inputStream()
            val result = runCatching { read(size) { input } }
            assertEquals(limit + 1, limit * 5 - input.available())
            assertTrue(result.exceptionOrNull() is TorrentTooLarge)
            assertTrue(picked.isEmpty() && dir.list()!!.isEmpty())
        }
    }

    @Test fun shortReadsAtLimitAndSameNamesStaySeparate() = runBlocking {
        val older = cache.newFile("same-123.torrent").apply { writeText("keep") }
        val bytes = ByteArray(limit) { it.toByte() }
        read(limit.toLong()) {
            object : ByteArrayInputStream(bytes) {
                override fun read(b: ByteArray, off: Int, len: Int) = super.read(b, off, minOf(3, len))
            }
        }
        read { byteArrayOf(9).inputStream() }
        assertEquals("keep", older.readText())
        assertEquals(2, picked.distinct().size)
        assertTrue(picked.all { it.parentFile == dir && it.extension == "torrent" })
        assertArrayEquals(bytes, picked.first().readBytes())
        assertArrayEquals(byteArrayOf(9), picked.last().readBytes())
    }

    @Test fun emptyFailedAndCancelledCopiesKeepOtherTasks() = runBlocking {
        val other = cache.newFile("same-123.torrent").apply { writeText("keep") }
        assertTrue(runCatching { read { ByteArray(0).inputStream() } }.isFailure)
        assertTrue(runCatching {
            read { object : ByteArrayInputStream(byteArrayOf(5)) {
                override fun read(b: ByteArray, off: Int, len: Int): Int {
                    if (available() == 0) throw IOException()
                    return super.read(b, off, len)
                }
            } }
        }.isFailure)
        val job = launch {
            read { object : ByteArrayInputStream(ByteArray(limit)) {
                override fun read(b: ByteArray, off: Int, len: Int): Int {
                    cancel()
                    return super.read(b, off, 1)
                }
            } }
        }
        job.join()
        assertTrue(job.isCancelled)
        assertTrue(picked.isEmpty())
        assertEquals(listOf(other), dir.listFiles()!!.toList())
        assertEquals("keep", other.readText())
    }

    @Test fun replacementDuringCloseIsNeverSubmittedOrDeleted() = runBlocking {
        for (fail in listOf(false, true)) {
            val old = dir.listFiles()!!.toSet()
            lateinit var replacement: File
            val result = runCatching {
                read { object : ByteArrayInputStream(byteArrayOf(1)) {
                    override fun close() {
                        replacement = dir.listFiles()!!.single { it !in old }
                        check(replacement.renameTo(File(dir, "moved-$fail")))
                        replacement.writeBytes(byteArrayOf(2))
                        inode++
                        if (fail) throw IOException()
                    }
                } }
            }
            assertTrue(result.isFailure && picked.isEmpty())
            assertArrayEquals(byteArrayOf(2), replacement.readBytes())
        }
    }

    @Test fun recheckAtHandoffAfterWaitingForMain() = runBlocking {
        val main = object : CoroutineDispatcher() {
            override fun dispatch(context: CoroutineContext, block: Runnable) {
                val file = dir.listFiles()!!.single()
                check(file.renameTo(File(dir, "moved")))
                file.writeText("keep")
                inode++
                block.run()
            }
        }
        val result = runCatching {
            importTorrent(dir, "same", 1, { byteArrayOf(1).inputStream() }, limit, main, { 1L to inode }) {
                picked += File(it)
            }
        }
        assertTrue(result.isFailure && picked.isEmpty())
        assertEquals("keep", dir.listFiles()!!.single { it.extension == "torrent" }.readText())
    }

    @Test fun cancellationBeforeAndAfterHandoff() = runBlocking {
        for (before in listOf(true, false)) {
            val main = object : CoroutineDispatcher() {
                override fun dispatch(context: CoroutineContext, block: Runnable) {
                    if (before) context.cancel()
                    block.run()
                }
            }
            val job = launch {
                importTorrent(dir, "same", 1, { byteArrayOf(1).inputStream() }, limit, main, { 1L to inode }) {
                    picked += File(it)
                    cancel()
                }
            }
            job.join()
            assertTrue(job.isCancelled)
            if (before) assertTrue(picked.isEmpty() && dir.list()!!.isEmpty())
            else assertArrayEquals(byteArrayOf(1), picked.single().readBytes())
        }
    }
}
