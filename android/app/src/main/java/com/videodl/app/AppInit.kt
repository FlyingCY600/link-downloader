package com.videodl.app

import android.app.Application
import android.content.Context
import android.util.Log
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.lifecycle.lifecycleScope
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Deferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.async
import kotlinx.coroutines.launch

class LinkApplication : Application() {
    val cloud by lazy { CloudModel(this) }
    val transfers by lazy { PanTransfers(this) }

    override fun onCreate() {
        super.onCreate()
        CrashLog.install(filesDir)
        Ffmpeg.attach(this)
        AppInit.ensure(this)
    }
}

/** 解析环境和保存登录用的加密一起准备。系统可能只恢复登录页，不能依赖主界面先创建。 */
object AppInit {
    const val ERROR = "解析组件初始化失败，请检查手机剩余空间，重新打开软件。仍然失败请覆盖安装"
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var startup: Deferred<Boolean>? = null

    @Synchronized
    fun ensure(ctx: Context): Deferred<Boolean> {
        val app = ctx.applicationContext
        return startup ?: scope.async {
            bridgeResult {
                if (!Python.isStarted()) Python.start(AndroidPlatform(app))
                PyBridge.init(app)
            }.isSuccess
        }.also { startup = it }
    }

    fun login(activity: ComponentActivity, open: () -> Unit) {
        activity.lifecycleScope.launch {
            val ok = ensure(activity).await()
            if (activity.isFinishing || activity.isDestroyed) return@launch
            if (ok) open() else {
                Toast.makeText(activity, ERROR, Toast.LENGTH_LONG).show()
                activity.finish()
            }
        }
    }
}

/** 只记类型。Python 的报错原文里可能有登录信息。不能吞掉界面离开时的协程取消。 */
internal inline fun <T> bridgeResult(block: () -> T): Result<T> = runCatching(block).onFailure {
    if (it is CancellationException || it is VirtualMachineError || it is ThreadDeath) throw it
    Log.w("videodl", "调用解析组件失败 " + it.javaClass.simpleName)
}
