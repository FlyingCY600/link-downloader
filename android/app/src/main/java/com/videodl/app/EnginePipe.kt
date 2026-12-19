package com.videodl.app

import java.io.OutputStream
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.ScheduledThreadPoolExecutor
import java.util.concurrent.ThreadFactory
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.RejectedExecutionException

/** 只有上一个版本缺编号时才识别原文。新编号即使不认识，也不能猜。 */
class EngineError(val message: String, code: String = "") {
    val code = code.ifEmpty {
        when {
            message == "已取消" -> "cancelled"
            "请先登录" in message -> "login_required"
            "登录已" in message -> "login_expired"
            "API ID" in message -> "api_required"
            "过期" in message -> "session_expired"
            else -> ""
        }
    }
    val expired get() = code == "session_expired"
    val login get() = taskLogin(code, false) || code == "api_required"
    val cancelled get() = code == "cancelled"
    fun isEmpty() = message.isEmpty()
    fun isNotEmpty() = message.isNotEmpty()
    override fun toString() = message

    companion object {
        fun taskLogin(code: String, old: Boolean) =
            if (code.isEmpty()) old else code == "login_required" || code == "login_expired"
    }
}

/** 任务的登记不能随着窗口消失。界面更新单独保存，窗口离开时立即放手。 */
internal class EngineReply(private val save: ((Any?, String) -> Unit)?, private var ui: ((Any?, EngineError) -> Unit)?) {
    fun detach() { ui = null }

    fun deliver(result: Any?, error: String, code: String = "") {
        try {
            save?.invoke(result, error)
        } finally {
            // 已登记的任务启动前台服务失败，也要让还在的页面结束等待。
            ui?.invoke(result, EngineError(error, code))
        }
    }
}

/** Android 的非阻塞输入管道。写不动时每隔一小段时间重新检查是否还要发这条指令。 */
internal interface EngineInput : java.io.Closeable {
    fun write(bytes: ByteArray, offset: Int, length: Int): Int
    fun awaitSpace(ms: Int)
}

/** 每个进程一条有界队列。指令写入和引擎执行是两段独立的等待。 */
internal class EnginePipe(private val input: EngineInput, private val now: () -> Long) {
    // 老设备若不允许创建私有管道，仍可使用进程的标准输入。即使系统写操作不响应，
    // 定时器也会结束调用方的等待，过期的排队指令不得在恢复后补发。
    constructor(stream: OutputStream, now: () -> Long) : this(object : EngineInput {
        override fun write(bytes: ByteArray, offset: Int, length: Int): Int {
            stream.write(bytes, offset, length)
            stream.flush()
            return length
        }
        override fun awaitSpace(ms: Int) = Unit
        override fun close() = stream.close()
    }, now)

    private val timer = ScheduledThreadPoolExecutor(1) { task ->
        Thread(task, "pan-expiry").apply { isDaemon = true }
    }.apply { removeOnCancelPolicy = true }
    private val writer = object : ThreadPoolExecutor(1, 1, 0L, TimeUnit.MILLISECONDS,
        ArrayBlockingQueue<Runnable>(128), ThreadFactory { task ->
            Thread(task, "pan-in").apply { isDaemon = true }
        }) {
        override fun terminated() {
            timer.shutdownNow()
            runCatching { input.close() }
        }
    }

    // 一个长 JSON 可能写到一半就被取消。先把这行标为无效，再发送下一行，
    // 确保引擎不会把两条指令拼起来，也不能执行上一条的残片。
    private var partial = false

    private fun writeLine(line: String, deadline: Long, active: () -> Boolean) {
        val bytes = (if (partial) "!\n$line" else line).toByteArray(Charsets.UTF_8)
        var offset = 0
        while (offset < bytes.size) {
            if (!active()) throw java.io.InterruptedIOException()
            val left = deadline - now()
            if (left <= 0) throw java.io.InterruptedIOException()
            // 最后的 JSON 结束符与换行一起原子写入。Linux 的 PIPE_BUF 为 4096。
            val remaining = bytes.size - offset
            val count = if (remaining > 4096) remaining - 2 else remaining
            val n = input.write(bytes, offset, count)
            if (n == 0) {
                input.awaitSpace(minOf(left, 80L).toInt())
            } else {
                check(n in 1..count)
                offset += n
                partial = offset < bytes.size
            }
        }
    }

    fun send(line: String, timeout: Long, wanted: () -> Boolean, failed: () -> Unit) {
        val wait = engineWriteTimeout(timeout)
        val deadline = now() + wait
        val finished = AtomicBoolean()
        fun fail() { if (finished.compareAndSet(false, true)) failed() }
        try {
            val expiry = timer.schedule({ fail() }, wait, TimeUnit.MILLISECONDS)
            writer.execute {
                try {
                    if (finished.get() || !wanted()) return@execute
                    writeLine(line, deadline) { !finished.get() && !Thread.currentThread().isInterrupted && wanted() }
                } catch (_: Exception) {
                    fail()
                } finally {
                    finished.set(true)
                    expiry.cancel(false)
                }
            }
        } catch (_: RejectedExecutionException) {
            fail()
        }
    }

    fun finish() { writer.shutdown() }
    fun close() {
        timer.shutdownNow()
        writer.shutdownNow()
    }
}

internal fun engineWriteTimeout(timeout: Long) = minOf(timeout, 5000L)

internal fun engineTimeout(method: String): Long = when (method) {
    "detect", "tgDetect" -> 3L
    "ping" -> 5L
    "listTasks", "getSettings" -> 15L
    "pollQR" -> 60L
    "openShare", "listDir", "tgOpen" -> 180L
    "tgLoginQR" -> 300L
    "listTree" -> 600L
    "addShareTasks", "tgDownload" -> 900L
    "tgScan" -> 3600L
    else -> 90L
} * 1000L
