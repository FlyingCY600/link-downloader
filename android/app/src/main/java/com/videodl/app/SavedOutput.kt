package com.videodl.app

import android.content.Context
import android.net.Uri
import org.json.JSONObject

/** 只登记实际保存成功的成品。实况的照片和视频同一序号，动态照片只有一个 URI。 */
data class SavedOutput(val uri: String, val role: String, val format: String, val number: Int, val identity: String) {
    fun json(): JSONObject = JSONObject().put("uri", uri).put("role", role).put("format", format).put("number", number)
        .put("identity", identity)

    suspend fun unchanged(ctx: Context): Boolean = identity.isNotEmpty() &&
        capture(ctx, Uri.parse(uri), role, format, number).identity == identity

    companion object {
        fun from(row: JSONObject) = SavedOutput(row.getString("uri"), row.getString("role"),
            row.getString("format"), row.optInt("number"), row.optString("identity"))

        suspend fun capture(ctx: Context, file: Storage.Written, role: String, format: String, number: Int = 0): SavedOutput {
            // 有真实路径的本机文件照常记录文件身份，其余只用刚才写出的摘要。
            if (file.digest.isNotEmpty() && (file.uri.authority != "com.android.externalstorage.documents" ||
                    Storage.pathOf(ctx, file.uri) == null))
                return SavedOutput(file.uri.toString(), role, format, number, file.digest)
            return capture(ctx, file.uri, role, format, number)
        }

        suspend fun capture(ctx: Context, uri: Uri, role: String, format: String, number: Int = 0): SavedOutput {
            // 记录不全不影响「已保存」，但不能自动上传、回收。
            val identity = runCatching {
                val local = uri.scheme == "file" || uri.authority == "media" ||
                    uri.authority == "com.android.externalstorage.documents"
                val path = if (local) Storage.pathOf(ctx, uri) else null
                if (path != null) PyBridge.outputIdentity(path) else {
                    // 图文重试和旧历史可能要从文档提供方读内容。打开之前、读取中途都看网络。
                    CloudKeepAlive.beforeRead()
                    ctx.contentResolver.openInputStream(uri)?.use { input ->
                        Storage.digest(input) { CloudKeepAlive.beforeRead() }
                    }
                }
            }.getOrNull().orEmpty()
            return SavedOutput(uri.toString(), role, format, number, identity)
        }
    }
}

/** 存到一半失败也保留系统已经返回的 URI。用原图序号和类型区分照片、实况视频。 */
internal class GalleryProgress(private val cancelled: () -> Boolean = { false }) {
    private val saved = mutableMapOf<Pair<Int, String>, SavedOutput>()

    inline fun save(number: Int, role: String, format: String, unchanged: (SavedOutput) -> Boolean,
                    write: () -> SavedOutput): List<SavedOutput> {
        val key = number to role
        // 同一张实况可能上次合成了，这次却要分开保存，反过来也可能。照片总是排在配对视频前面。
        if (role == "live" && saved[number to "image"]?.format == "MP.jpg") return emptyList()
        val previous = saved[key]?.takeIf(unchanged)
        if (previous != null) {
            if (format != "MP.jpg" || previous.format == "MP.jpg") return listOf(previous)
            // 旧的静态图必须配上已保存的那段视频，才抵得上一张动态照片。
            saved[number to "live"]?.takeIf(unchanged)?.let { return listOf(previous, it) }
        }
        // 核对旧文件可能耗时。取消后连创建新文件的请求也不要发给文档提供方。
        if (cancelled()) throw java.util.concurrent.CancellationException("已取消")
        // 原件被删或替换时另存，照常让系统处理同名文件。
        return listOf(write().also { saved[key] = it })
    }
}
