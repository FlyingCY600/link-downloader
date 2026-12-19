package com.videodl.app

import android.system.Os
import android.system.OsConstants
import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.withContext
import java.io.File
import java.io.IOException
import java.io.InputStream
import java.nio.file.Files
import java.nio.file.LinkOption.NOFOLLOW_LINKS
import java.nio.file.StandardOpenOption.CREATE_NEW
import java.util.UUID
import kotlin.coroutines.coroutineContext

internal const val TORRENT_LIMIT_MIB = 32
internal class TorrentTooLarge : IOException()

private fun torrentIdentity(file: File): Pair<Long, Long> {
    val stat = Os.lstat(file.path)
    check(OsConstants.S_ISREG(stat.st_mode) && stat.st_ino != 0L)
    return stat.st_dev to stat.st_ino
}

/** 只缓存本次选择的种子。交给解析后还会按路径重开，失败或取消时才清理。 */
internal suspend fun importTorrent(dir: File, name: String, knownSize: Long?, open: () -> InputStream,
                                   limit: Int = TORRENT_LIMIT_MIB shl 20, submitOn: CoroutineDispatcher = Dispatchers.Main,
                                   identity: (File) -> Pair<Long, Long> = ::torrentIdentity,
                                   submit: (String) -> Unit) {
    if (knownSize != null && knownSize > limit) throw TorrentTooLarge()
    coroutineContext.ensureActive()
    check(dir.mkdirs() || Files.isDirectory(dir.toPath(), NOFOLLOW_LINKS))
    val file = File(dir, "$name-${UUID.randomUUID()}.torrent")
    var created: Pair<Long, Long>? = null
    var submitted = false
    try {
        open().use { input ->
            Files.newOutputStream(file.toPath(), CREATE_NEW).use { out ->
                created = identity(file)
                // 文件提供方可能不报大小或报小了。最多多读一个字节判断超限，不把它写进缓存。
                val buf = ByteArray(65536)
                var left = limit
                while (true) {
                    coroutineContext.ensureActive()
                    val n = input.read(buf, 0, minOf(buf.size, left + 1))
                    if (n < 0) break
                    if (n == 0) throw IOException()
                    if (n > left) throw TorrentTooLarge()
                    out.write(buf, 0, n)
                    left -= n
                }
                if (left == limit) throw IOException()
            }
        }
        withContext(submitOn) {
            ensureActive()
            // 等界面线程时路径也可能被替换。这里只核对本地文件身份，不读内容。
            check(identity(file) == created)
            submit(file.path)
            submitted = true
        }
    } finally {
        if (!submitted && created != null) runCatching {
            if (identity(file) == created) file.delete()
        }
    }
}
