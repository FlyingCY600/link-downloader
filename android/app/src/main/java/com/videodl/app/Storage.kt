package com.videodl.app

import android.content.ContentResolver
import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.net.Uri
import android.os.Environment
import android.provider.DocumentsContract
import android.provider.DocumentsContract.Document
import android.provider.MediaStore
import android.system.Os
import android.system.OsConstants
import java.io.File

/**
 * 保存到手机的「下载/链接解析下载器」文件夹（Android 10+ 不需要存储权限）。网盘文件在里面的「网盘」文件夹。
 *
 * 保存位置（设置 → 下载 →「保存位置」，存在 settings 的 save_location / save_tree / save_hide）：
 *  - download（默认）：「下载/链接解析下载器」，图文在相册「图片/链接解析下载器」；
 *  - movies：视频存「影片/链接解析下载器」（个别手机的相册不显示「下载」里的视频），其余同默认；
 *  - tree：用户自己选的文件夹（系统文件夹授权，可以选「.」开头的隐藏文件夹），视频、字幕、图文、封面都放这里；
 *    save_hide 开着时文件夹里放 .nomedia，相册不显示。
 * 网盘、磁力、Telegram 是 Go 引擎直接写文件，还在「下载/链接解析下载器」里（帮助里写明了）。
 */
object Storage {
    const val FOLDER = "链接解析下载器"
    const val DANMAKU_FOLDER = "弹幕数据"
    const val SUBS_FOLDER = "字幕"          // 主文件夹里只放视频（用户要求）

    private fun prefs(ctx: Context) = ctx.getSharedPreferences("settings", Context.MODE_PRIVATE)
    fun location(ctx: Context): String = prefs(ctx).getString("save_location", "download") ?: "download"

    /** 自己选的文件夹（选了「自选文件夹」、而且还有写权限时）；否则 null（存到默认位置） */
    fun tree(ctx: Context): Uri? {
        if (location(ctx) != "tree") return null
        val s = prefs(ctx).getString("save_tree", "").orEmpty()
        if (s.isEmpty()) return null
        val u = Uri.parse(s)
        return u.takeIf { ctx.contentResolver.persistedUriPermissions.any { p -> p.uri == u && p.isWritePermission } }
    }

    /** 选好文件夹后：记住授权（重启手机也有效），放掉以前选的那个 */
    fun chooseTree(ctx: Context, uri: Uri) {
        val r = ctx.contentResolver
        val flags = Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION
        r.takePersistableUriPermission(uri, flags)
        r.persistedUriPermissions.filter { it.uri != uri }.forEach { runCatching { r.releasePersistableUriPermission(it.uri, flags) } }
        prefs(ctx).edit().putString("save_tree", uri.toString()).putString("save_location", "tree").apply()
        applyHide(ctx)
    }

    /** 给用户看的文件夹名：「内部存储/Movies/.私密」「SD 卡/视频」 */
    fun treeLabel(tree: Uri): String {
        val id = runCatching { DocumentsContract.getTreeDocumentId(tree) }.getOrDefault("")
        val vol = id.substringBefore(':')
        val path = id.substringAfter(':', "")
        val root = when {
            vol == "primary" -> "内部存储"
            vol.isEmpty() || tree.authority != "com.android.externalstorage.documents" -> ""
            else -> "SD 卡"
        }
        return listOf(root, path).filter { it.isNotEmpty() }.joinToString("/").ifEmpty { "选的文件夹" }
    }

    /** 视频现在存在哪（给用户看）：「下载/链接解析下载器」「影片/链接解析下载器」「内部存储/Movies/.私密」 */
    fun describe(ctx: Context): String = tree(ctx)?.let { treeLabel(it) } ?: when (location(ctx)) {
        "movies" -> "影片/$FOLDER"
        else -> "下载/$FOLDER"
    }

    /** 字幕、弹幕数据存在哪（给用户看，见 saveExtra） */
    fun describeExtra(ctx: Context, subfolder: String): String = (tree(ctx)?.let { treeLabel(it) } ?: "下载/$FOLDER") + "/$subfolder"

    /** 图文帖的图片存在哪（给用户看） */
    fun describePictures(ctx: Context): String = tree(ctx)?.let { treeLabel(it) } ?: "相册「$FOLDER」"

    // 同一个文档地址可以换成另一份文件。只认本软件创建且没有变过的空文件。
    private fun markerIdentity(r: ContentResolver, uri: Uri): String? =
        r.openFileDescriptor(uri, "r")?.use {
            val s = Os.fstat(it.fileDescriptor)
            if (!OsConstants.S_ISREG(s.st_mode) || s.st_ino == 0L || s.st_size != 0L) null
            else "$uri/${s.st_dev}/${s.st_ino}/${s.st_ctim.tv_sec}/${s.st_ctim.tv_nsec}"
        }

    internal fun syncMarker(hide: Boolean, mine: String?, exists: Boolean, create: () -> String?,
                            current: () -> String?, remove: () -> Boolean): String? {
        if (!exists) return if (hide) create() else null
        if (mine == null || current() != mine) return null
        return if (!hide && remove()) null else mine
    }

    /** 「不让相册显示」只管理本软件在这个文件夹新建的 .nomedia。 */
    @Synchronized
    fun applyHide(ctx: Context) {
        val tree = tree(ctx) ?: return
        val p = prefs(ctx)
        val key = "created_nomedia:$tree"
        runCatching {
            val r = ctx.contentResolver
            val root = DocumentsContract.getTreeDocumentId(tree)
            fun find() = findChild(r, tree, root, ".nomedia")?.let {
                DocumentsContract.buildDocumentUriUsingTree(tree, it.first)
            }
            val existing = find()
            val mine = syncMarker(p.getBoolean("save_hide", false), p.getString(key, null), existing != null,
                create = {
                    val created = DocumentsContract.createDocument(r, DocumentsContract.buildDocumentUriUsingTree(tree, root),
                        "application/octet-stream", ".nomedia")
                    created?.takeIf { it == find() }?.let { markerIdentity(r, it) }
                },
                current = { markerIdentity(r, checkNotNull(existing)) },
                remove = { DocumentsContract.deleteDocument(r, checkNotNull(existing)) })
            p.edit().putString(key, mine).apply()
        }.onFailure { android.util.Log.w("videodl", "设置 .nomedia 失败", it) }
    }

    /** 自选文件夹可能来自远程网盘。写出时顺便计算摘要，不为备份再下载一遍。 */
    data class Written(val uri: Uri, val digest: String = "")

    internal fun writeAndHash(out: java.io.OutputStream, write: (java.io.OutputStream) -> Unit): String {
        val hash = java.security.MessageDigest.getInstance("SHA-256")
        java.security.DigestOutputStream(out, hash).use(write)
        return sha256(hash)
    }

    private fun sha256(hash: java.security.MessageDigest) =
        "sha256:" + hash.digest().joinToString("") { "%02x".format(it) }

    /** 下载好的视频、音频（主文件）：按保存位置存；GIF 是图片，存到相册（「图片/链接解析下载器」） */
    fun saveMedia(ctx: Context, src: File, displayName: String, mime: String, tree: Uri?, isCancelled: () -> Boolean): Written {
        if (mime.startsWith("image/")) return saveToPictures(ctx, src, "", displayName, mime, tree, isCancelled)
        tree?.let { return writeToTree(ctx, it, "", displayName, mime) { out -> copy(src, out, isCancelled) } }
        if (location(ctx) == "movies" && mime.startsWith("video/")) {
            return Written(save(ctx, MediaStore.Video.Media.EXTERNAL_CONTENT_URI, "${Environment.DIRECTORY_MOVIES}/$FOLDER",
                displayName, mime) { out -> copy(src, out, isCancelled) })
        }
        return Written(saveToDownloads(ctx, src, displayName, mime, isCancelled = isCancelled))
    }

    // 写入前才判断实际目标。未获授权而回落到本机的文件不需要访问云端。
    private fun extraTree(ctx: Context, allowWrite: (Boolean) -> Boolean): Uri? {
        val target = tree(ctx)
        if (!allowWrite(target != null)) throw java.util.concurrent.CancellationException("已跳过附件")
        return target
    }

    /** 字幕、弹幕数据这些附属文件：自选文件夹时放在它里面的子文件夹，否则在「下载/链接解析下载器/<子文件夹>」 */
    fun saveExtra(ctx: Context, src: File, displayName: String, mime: String, subfolder: String,
                  isCancelled: () -> Boolean, allowWrite: (Boolean) -> Boolean): Written {
        extraTree(ctx, allowWrite)?.let { return writeToTree(ctx, it, subfolder, displayName, mime) { out -> copy(src, out, isCancelled) } }
        return Written(saveToDownloads(ctx, src, displayName, mime, subfolder, isCancelled))
    }

    internal fun copy(src: File, out: java.io.OutputStream, isCancelled: () -> Boolean) {
        src.inputStream().use { input ->
            val buf = ByteArray(1 shl 20)
            while (true) {
                if (isCancelled()) throw java.util.concurrent.CancellationException("已取消")
                val n = input.read(buf)
                if (n < 0) break
                out.write(buf, 0, n)
            }
        }
    }

    /** 在自选文件夹（下面的 subPath 子文件夹，没有就建）里新建文件并写入；同名时系统会自动加「 (1)」 */
    private fun writeToTree(ctx: Context, tree: Uri, subPath: String, displayName: String, mime: String,
                            write: (java.io.OutputStream) -> Unit): Written {
        val r = ctx.contentResolver
        var dirId = DocumentsContract.getTreeDocumentId(tree)
        for (part in subPath.split('/').filter { it.isNotEmpty() }) {
            dirId = findChild(r, tree, dirId, part)?.takeIf { it.second == Document.MIME_TYPE_DIR }?.first
                ?: DocumentsContract.createDocument(r, DocumentsContract.buildDocumentUriUsingTree(tree, dirId), Document.MIME_TYPE_DIR, part)
                    ?.let { DocumentsContract.getDocumentId(it) }
                ?: error("没法在保存位置建文件夹「$part」")
        }
        val uri = DocumentsContract.createDocument(r, DocumentsContract.buildDocumentUriUsingTree(tree, dirId), mime, displayName)
            ?: error("没法在保存位置「${treeLabel(tree)}」新建文件")
        try {
            return Written(uri, writeAndHash(checkNotNull(r.openOutputStream(uri, "w")), write))
        } catch (e: Exception) {
            runCatching { DocumentsContract.deleteDocument(r, uri) }
            throw e
        }
    }

    /** 文件夹里叫 name 的文件：(documentId, mime)；没有返回 null */
    private fun findChild(r: ContentResolver, tree: Uri, parentId: String, name: String): Pair<String, String>? {
        val children = DocumentsContract.buildChildDocumentsUriUsingTree(tree, parentId)
        r.query(children, arrayOf(Document.COLUMN_DOCUMENT_ID, Document.COLUMN_DISPLAY_NAME, Document.COLUMN_MIME_TYPE),
            null, null, null)?.use { c ->
            while (c.moveToNext()) if (c.getString(1) == name) return c.getString(0) to (c.getString(2) ?: "")
        }
        return null
    }

    /** 自选文件夹里的文件读不到真实路径（云盘上传要路径）：复制一份到缓存，传完删掉 */
    suspend fun cacheCopy(ctx: Context, uri: Uri, name: String, beforeRead: suspend () -> Unit): String? = runCatching {
        beforeRead()
        ctx.contentResolver.openInputStream(uri)!!.use { input ->
            copyUpload(ctx.cacheDir, input, name) { beforeRead() }.path
        }
    }.getOrNull()

    internal inline fun copyUpload(cache: File, input: java.io.InputStream, name: String,
                                  beforeRead: () -> Unit = {}): File {
        // 单独目录保留原文件名。创建不成功就停，不能复用同名的旧文件。
        val dir = File(File(cache, "cloud_upload"), java.util.UUID.randomUUID().toString())
        check(dir.mkdirs())
        val f = File(dir, safeName(name, 120))
        check(f.createNewFile())
        try {
            f.outputStream().use { out ->
                val buf = ByteArray(1 shl 20)
                while (true) {
                    beforeRead()
                    val n = input.read(buf)
                    if (n < 0) break
                    out.write(buf, 0, n)
                }
            }
            return f
        } catch (e: Exception) {
            f.delete()
            dir.delete()
            throw e
        }
    }

    internal inline fun digest(input: java.io.InputStream, beforeRead: () -> Unit = {}): String {
        val hasher = java.security.MessageDigest.getInstance("SHA-256")
        val bytes = ByteArray(65536)
        while (true) {
            beforeRead()
            val n = input.read(bytes)
            if (n < 0) break
            hasher.update(bytes, 0, n)
        }
        return sha256(hasher)
    }

    internal fun dropUpload(cache: File, file: File): Boolean {
        val dir = file.parentFile ?: return false
        if (dir.parentFile != File(cache, "cloud_upload") || dir.canonicalFile != dir.absoluteFile ||
            runCatching { java.util.UUID.fromString(dir.name) }.isFailure) return false
        if (!file.delete()) return false
        dir.delete()              // 仅空目录
        return true
    }

    fun safeName(name: String, limit: Int = 80): String =
        name.replace('|', '｜').replace(':', '：').replace('?', '？')      // 和电脑版一致：换成全角
            .replace(Regex("[\\\\/*\"<>\\r\\n\\t]+"), " ").replace(Regex("\\s{2,}"), " ")
            .trim().trim('.').take(limit).let { if (it.lastOrNull()?.isHighSurrogate() == true) it.dropLast(1) else it }     // 表情别切成半个
            .ifBlank { "video" }

    /** content:// 地址对应的真实文件路径（App 自己保存的文件可以按路径读，上传谷歌云盘用）；找不到返回 null */
    fun pathOf(ctx: Context, uri: Uri): String? = runCatching {
        if (uri.scheme == "file") return uri.path
        if (uri.authority == "com.android.externalstorage.documents") {      // 自选文件夹里的文件
            val id = DocumentsContract.getDocumentId(uri)
            return if (id.startsWith("primary:")) "${Environment.getExternalStorageDirectory().path}/${id.removePrefix("primary:")}"
                .takeIf { File(it).canRead() } else null
        }
        ctx.contentResolver.query(uri, arrayOf(MediaStore.MediaColumns.DATA), null, null, null)?.use {
            if (it.moveToFirst()) it.getString(0) else null
        }
    }.getOrNull()?.takeIf { java.io.File(it).isFile }

    /** [subfolder]：在「下载/链接解析下载器」下再建一层（如「弹幕数据」）。
     *  [isCancelled]：大文件复制中途点了「取消」就停下，写了一半的文件删掉（抛 CancellationException） */
    fun saveToDownloads(ctx: Context, src: File, displayName: String, mime: String, subfolder: String = "",
                        isCancelled: () -> Boolean = { false }): Uri {
        val dir = "${Environment.DIRECTORY_DOWNLOADS}/$FOLDER" + if (subfolder.isNotEmpty()) "/$subfolder" else ""
        return save(ctx, MediaStore.Downloads.EXTERNAL_CONTENT_URI, dir, displayName, mime) { out -> copy(src, out, isCancelled) }
    }

    /** 图文帖的图片（和实况视频）存到相册：「图片/链接解析下载器/<标题>/」。视频走视频库（同一个文件夹，相册里一起显示）。 */
    fun saveToPictures(ctx: Context, src: File, folder: String, displayName: String, mime: String,
                       tree: Uri?, isCancelled: () -> Boolean): Written {
        tree?.let { return writeToTree(ctx, it, folder, displayName, mime) { out -> copy(src, out, isCancelled) } }
        val dir = "${Environment.DIRECTORY_PICTURES}/$FOLDER" + if (folder.isNotEmpty()) "/$folder" else ""
        val collection = if (mime.startsWith("video/")) MediaStore.Video.Media.EXTERNAL_CONTENT_URI
                         else MediaStore.Images.Media.EXTERNAL_CONTENT_URI
        return Written(save(ctx, collection, dir, displayName, mime) { out -> copy(src, out, isCancelled) })
    }

    /** 封面存到相册（「图片/链接解析下载器」），统一转成 JPG，相册和各种 App 都能直接看。 */
    fun saveCover(ctx: Context, src: File, displayName: String, allowWrite: (Boolean) -> Boolean,
                  isCancelled: () -> Boolean): Written {
        if (isCancelled()) throw java.util.concurrent.CancellationException("已跳过封面")
        val dir = "${Environment.DIRECTORY_PICTURES}/$FOLDER"
        val isJpeg = src.extension.lowercase() in setOf("jpg", "jpeg")
        val bmp = if (isJpeg) null else BitmapFactory.decodeFile(src.absolutePath)
        val write: (java.io.OutputStream) -> Unit = { out ->
            if (bmp != null) {
                if (isCancelled()) throw java.util.concurrent.CancellationException("已跳过封面")
                check(bmp.compress(Bitmap.CompressFormat.JPEG, 95, out)) { "封面转换失败" }
                if (isCancelled()) throw java.util.concurrent.CancellationException("已跳过封面")
            } else {
                copy(src, out, isCancelled)
            }
        }
        try {
            extraTree(ctx, allowWrite)?.let { return writeToTree(ctx, it, "", "$displayName.jpg", "image/jpeg", write) }
            return Written(save(ctx, MediaStore.Images.Media.EXTERNAL_CONTENT_URI, dir, "$displayName.jpg", "image/jpeg", write))
        } finally {
            bmp?.recycle()
        }
    }

    private fun save(ctx: Context, collection: Uri, relativePath: String, displayName: String, mime: String,
                     write: (java.io.OutputStream) -> Unit): Uri {
        val resolver = ctx.contentResolver
        val values = ContentValues().apply {
            put(MediaStore.MediaColumns.DISPLAY_NAME, displayName)
            put(MediaStore.MediaColumns.MIME_TYPE, mime)
            put(MediaStore.MediaColumns.RELATIVE_PATH, relativePath)
            put(MediaStore.MediaColumns.IS_PENDING, 1)
        }
        val uri = resolver.insert(collection, values) ?: error("无法在「$relativePath」创建文件")
        publishPending(
            write = { resolver.openOutputStream(uri)!!.use(write) },
            publish = {
                values.clear()
                values.put(MediaStore.MediaColumns.IS_PENDING, 0)
                resolver.update(uri, values, null, null)
            },
            discard = { resolver.delete(uri, "${MediaStore.MediaColumns.IS_PENDING} = 1", null) })
        return uri
    }

    internal fun publishPending(write: () -> Unit, publish: () -> Int, discard: () -> Unit) {
        try {
            write()
            check(publish() == 1) { "未能完成文件保存" }
        } catch (e: Exception) {
            // 只清本次新建、且尚未发布的那一行。清理失败也要把原来的错误报给用户。
            runCatching(discard)
            throw e
        }
    }

    fun mimeOf(ext: String): String = when (ext.lowercase()) {
        "mp4", "m4v" -> "video/mp4"
        "webm" -> "video/webm"
        "ts" -> "video/mp2t"
        "m4a" -> "audio/mp4"
        "mp3" -> "audio/mpeg"
        "jpg", "jpeg" -> "image/jpeg"
        "webp" -> "image/webp"
        "png" -> "image/png"
        "gif" -> "image/gif"
        "heic" -> "image/heic"
        "avif" -> "image/avif"
        "mov" -> "video/quicktime"
        "xml" -> "text/xml"
        else -> "application/octet-stream"
    }
}
