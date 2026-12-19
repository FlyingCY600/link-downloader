package com.videodl.app

import android.os.SystemClock
import android.system.ErrnoException
import android.system.Os
import android.system.OsConstants
import android.system.StructPollfd
import java.io.File
import java.io.FileDescriptor
import java.util.UUID

/**
 * 默认的 Process.outputStream 写满时可以永久阻塞，线程中断也不能保证叫醒它。
 * 给子进程的标准输入接一条应用私有 FIFO，只有写端非阻塞，读取方式和原协议不变。
 * 子进程启动后立即去掉目录项。仅在设备不支持这种管道时退回原标准输入。
 */
internal fun startEngineProcess(pb: ProcessBuilder, dir: File): Pair<Process, EnginePipe> {
    val path = File(dir, ".stdin-" + UUID.randomUUID())
    val flags = OsConstants.O_NONBLOCK or OsConstants.O_CLOEXEC or OsConstants.O_NOFOLLOW
    var reader: FileDescriptor? = null
    var writer: FileDescriptor? = null
    var created: android.system.StructStat? = null
    try {
        Os.mkfifo(path.path, 0x180) // 0600
        created = Os.lstat(path.path)
        // 暂时保留一个读端，让写端和 ProcessBuilder 打开文件时都不必等另一方。
        reader = Os.open(path.path, OsConstants.O_RDONLY or flags, 0)
        val fd = Os.open(path.path, OsConstants.O_WRONLY or flags, 0)
        writer = fd
        val input = NonblockingEngineInput(fd)
        val p = pb.redirectInput(path).start()
        writer = null // 写端交给该进程的唯一写线程
        return p to EnginePipe(input, SystemClock::elapsedRealtime)
    } catch (_: ErrnoException) {
        // 某些系统不允许在应用目录创建 FIFO。
    } catch (_: java.io.IOException) {
        // 系统可能不支持以 FIFO 作为进程输入。启动失败才允许回退。
    } finally {
        created?.let { expected ->
            runCatching {
                val file = Os.lstat(path.path)
                if (file.st_ino == expected.st_ino && file.st_dev == expected.st_dev &&
                    OsConstants.S_ISFIFO(file.st_mode)) Os.remove(path.path)
            }
        }
        reader?.let { runCatching { Os.close(it) } }
        writer?.let { runCatching { Os.close(it) } }
    }
    val p = pb.redirectInput(ProcessBuilder.Redirect.PIPE).start()
    return p to EnginePipe(p.outputStream, SystemClock::elapsedRealtime)
}

private class NonblockingEngineInput(private val fd: FileDescriptor) : EngineInput {
    private val poll = arrayOf(StructPollfd().also {
        it.fd = fd
        it.events = OsConstants.POLLOUT.toShort()
    })

    override fun write(bytes: ByteArray, offset: Int, length: Int): Int = try {
        Os.write(fd, bytes, offset, length)
    } catch (e: ErrnoException) {
        if (e.errno != OsConstants.EAGAIN && e.errno != OsConstants.EINTR) throw e
        0
    }

    override fun awaitSpace(ms: Int) {
        try {
            Os.poll(poll, ms)
        } catch (e: ErrnoException) {
            if (e.errno != OsConstants.EINTR) throw e
        }
    }

    override fun close() = Os.close(fd)
}
