package com.videodl.app

import android.app.Application
import android.net.Uri
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.lifecycle.viewModelScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject

internal class HistoryModel(private val vm: MainViewModel) {
    val history = mutableStateListOf<HistoryRecord>()

    // ------------------------------------------------------------ 历史
    // 历史记录页默认是「解析记录」（视频和网盘分享都记，点一下重新解析）；「已下载的视频」是下载记录。
    // 侧边栏：视频分区里是下载好的视频，网盘分区里是网盘分享的解析记录，「最近下载」只放下载好的视频。

    var historySearch by mutableStateOf("")
    /** parses 解析记录 / downloads 下载好的视频 */
    var historyMode by mutableStateOf("parses")
    /** 解析记录只看一类：空 = 全部，video / pan */
    var historyKind by mutableStateOf("")
    /** 只看某个分区（-1 = 不限） */
    var historySection by mutableStateOf(-1L)
    var sections by mutableStateOf(listOf<Section>())
    val parses = mutableStateListOf<ParseRecord>()
    var counts by mutableStateOf(JSONObject())
    /** 侧边栏「最近下载」（只有下载好的视频，不受历史页筛选影响） */
    val recent = mutableStateListOf<HistoryRecord>()
    /** 搜索页的结果：解析记录 + 下载好的视频 */
    val searchResults = mutableStateListOf<HistoryRecord>()
    val searchParses = mutableStateListOf<ParseRecord>()
    var searchQuery by mutableStateOf("")
    /** 正在重命名 / 移至分区的记录、正在编辑的分区（界面据此弹窗） */
    var renaming by mutableStateOf<HistoryRecord?>(null)
    var detailsOf by mutableStateOf<HistoryRecord?>(null)
    var moving by mutableStateOf<HistoryRecord?>(null)
    var renamingParse by mutableStateOf<ParseRecord?>(null)
    var movingParse by mutableStateOf<ParseRecord?>(null)
    var sectionEditor by mutableStateOf<SectionEdit?>(null)

    private data class Scope(val mode: String, val section: Long, val kind: String, val query: String)
    private fun currentScope() = Scope(historyMode, historySection, historyKind, historySearch)
    private var shown: Scope? = null
    private val version = java.util.concurrent.atomic.AtomicLong()
    var selection by mutableStateOf<Set<Long>?>(null)

    fun toggle(id: Long) {
        val ids = selection ?: return
        selection = if (id in ids) ids - id else ids + id
    }

    fun submitSelection() {
        val ids = selection ?: return
        if (shown != currentScope() || historyMode != "parses") return
        val urls = historyInputs(parses, ids)
        if (urls.isEmpty()) return
        selection = null
        vm.submitHistory(urls)
    }

    fun loadHistory(search: String = historySearch, afterParse: Boolean = false) {
        val scope = currentScope()
        val generation = version.incrementAndGet()
        if (scope != shown) {
            selection = null
            parses.clear()
        }
        vm.viewModelScope.launch(Dispatchers.IO) {
            if (!vm.awaitReady()) return@launch
            val downloads = scope.mode == "downloads"
            // 解析只写解析记录。即使上次看的是下载页，也只需要首页最近的 40 条。
            val list = if (downloads && !afterParse) runCatching { parseRecords(PyBridge.historyList(search, scope.section), ::uriExists) }.getOrNull() else null
            val pl = if (!downloads) runCatching { parseParses(PyBridge.parseList(search, if (scope.section >= 0) "" else scope.kind,
                scope.section)) }.getOrNull() else null
            val recentList = runCatching { parseRecords(PyBridge.historyList("", -1, 40), ::uriExists) }.getOrNull()
            val secs = runCatching { PyBridge.sections() }.getOrNull()?.let(::historySections)
            val c = runCatching { PyBridge.parseCounts() }.getOrNull()
            withContext(Dispatchers.Main) {
                if (scope != currentScope()) return@withContext
                list?.let { history.clear(); history.addAll(it) }
                if (generation != version.get()) return@withContext
                pl?.let { rows ->
                    parses.clear()
                    parses.addAll(rows)
                    selection = selection?.intersect(rows.map { it.id }.toSet())?.takeIf { rows.isNotEmpty() }
                }
                shown = scope
                recentList?.let { recent.clear(); recent.addAll(it) }
                secs?.let { sections = it }
                c?.let { counts = it }
                if (historySection >= 0 && sections.none { it.id == historySection }) {
                    historySection = -1
                    loadHistory()
                }
            }
        }
    }

    fun search(q: String) {
        searchQuery = q
        vm.viewModelScope.launch(Dispatchers.IO) {
            if (!vm.awaitReady()) return@launch
            val pl = runCatching { parseParses(PyBridge.parseList(q.trim(), "", -1, if (q.isBlank()) 30 else 60)) }.getOrNull()
            val list = if (q.isBlank()) emptyList() else runCatching { parseRecords(PyBridge.historyList(q.trim(), -1, 60), ::uriExists) }.getOrNull()
            withContext(Dispatchers.Main) {
                if (searchQuery == q) {
                    pl?.let { searchParses.clear(); searchParses.addAll(it) }
                    list?.let { searchResults.clear(); searchResults.addAll(it) }
                }
            }
        }
    }

    /** 历史记录、分区改动后：刷新历史页、侧边栏和搜索结果 */
    private fun afterChange() {
        loadHistory()
        search(searchQuery)
    }

    /** 解析成功后刷新（记录是在解析的同时写进去的） */
    fun afterParseRecorded() = loadHistory(afterParse = true)

    /** 打开某个分区（-1 = 全部解析记录）：视频分区看下载好的视频，网盘分区看网盘分享的解析记录 */
    fun showSection(id: Long) {
        val kind = sections.firstOrNull { it.id == id }?.kind
        historySection = id
        historyMode = if (kind == "video") "downloads" else "parses"
        historyKind = if (kind == "pan") "pan" else ""
        historySearch = ""
        loadHistory("")
    }

    /** 解析记录：全部 / 视频 / 网盘 */
    fun filterKind(kind: String) {
        historyMode = "parses"; historyKind = kind; historySection = -1
        loadHistory()
    }

    fun showDownloads() {
        historyMode = "downloads"; historyKind = ""; historySection = -1
        loadHistory()
    }

    fun deleteHistory(rec: HistoryRecord) {
        vm.bridgeJob {
            PyBridge.historyDelete(rec.id)
            withContext(Dispatchers.Main) { DownloadRepo.historyRemoved(rec.id); afterChange() }
        }
    }

    /** 清空：下载记录，或者解析记录（全部 / 只清一类） */
    fun clearHistory() {
        val downloads = historyMode == "downloads"
        val kind = historyKind
        vm.bridgeJob {
            if (downloads) PyBridge.historyClear() else PyBridge.parseClear(kind)
            withContext(Dispatchers.Main) {
                if (downloads) DownloadRepo.historyRemoved()
                afterChange()
            }
        }
    }

    /** 重命名：只改 App 里显示的名字，不动文件；留空 = 恢复原标题 */
    fun renameRecord(rec: HistoryRecord, title: String) {
        vm.bridgeJob {
            PyBridge.historyRename(rec.id, title.trim())
            afterChange()
            withContext(Dispatchers.Main) { vm.toast(if (title.isBlank()) "已恢复原标题" else "✓ 已重命名") }
        }
    }

    /** sectionId < 0 = 移出分区 */
    fun moveRecord(rec: HistoryRecord, sectionId: Long) {
        vm.bridgeJob {
            PyBridge.historyMove(rec.id, sectionId)
            afterChange()
            val name = sections.firstOrNull { it.id == sectionId }?.name
            withContext(Dispatchers.Main) { vm.toast(if (name != null) "✓ 已移至「$name」" else "已移出分区") }
        }
    }

    // ---- 解析记录
    /** 重新解析一条记录（回到首页） */
    fun reparse(url: String) = vm.submit(url)

    fun renameParse(rec: ParseRecord, title: String) {
        vm.bridgeJob {
            PyBridge.parseRename(rec.id, title.trim())
            afterChange()
            withContext(Dispatchers.Main) { vm.toast(if (title.isBlank()) "已恢复原标题" else "✓ 已重命名") }
        }
    }

    fun moveParse(rec: ParseRecord, sectionId: Long) {
        vm.bridgeJob {
            PyBridge.parseMove(rec.id, sectionId)
            afterChange()
            val name = sections.firstOrNull { it.id == sectionId }?.name
            withContext(Dispatchers.Main) { vm.toast(if (name != null) "✓ 已移至「$name」" else "已移出分区") }
        }
    }

    fun deleteParse(rec: ParseRecord) {
        vm.bridgeJob { PyBridge.parseDelete(rec.id); afterChange() }
    }

    fun createSection(name: String, icon: String, moveIn: HistoryRecord? = null, kind: String = "video", moveParse: ParseRecord? = null) {
        vm.bridgeJob {
            val id = PyBridge.sectionCreate(name.trim(), icon, kind)
            moveIn?.let { PyBridge.historyMove(it.id, id) }
            moveParse?.let { PyBridge.parseMove(it.id, id) }
            afterChange()
            withContext(Dispatchers.Main) {
                vm.toast("✓ 已新建${if (kind == "pan") "网盘" else "视频"}分区「${name.trim()}」" + if (moveIn != null || moveParse != null) "，已移进去" else "")
            }
        }
    }

    fun updateSection(s: Section, name: String, icon: String) {
        vm.bridgeJob { PyBridge.sectionUpdate(s.id, name.trim(), if (s.builtin) "" else icon); afterChange() }
    }

    /** 内置分区不能删，但可以从侧边栏移除（里面的记录都还在）；hidden = false 放回来 */
    fun hideSection(s: Section, hidden: Boolean = true) {
        vm.bridgeJob {
            PyBridge.sectionHidden(s.id, hidden)
            afterChange()
            withContext(Dispatchers.Main) {
                vm.toast(if (hidden) "已从侧边栏移除「${s.name}」，记录还在。想找回：点分区标题右边的 +，再点「已移除」" else "「${s.name}」已放回侧边栏")
            }
        }
    }

    fun deleteSection(s: Section) {
        vm.bridgeJob {
            PyBridge.sectionDelete(s.id)
            afterChange()
            withContext(Dispatchers.Main) { vm.toast("已删除分区「${s.name}」，里面的记录回到所属平台的分区") }
        }
    }

    /** 下载的文件还在不在（用户可能在相册/文件管理里删了） */
    fun uriExists(uri: String): Boolean {
        if (!uri.startsWith("content://")) return false
        return runCatching {
            vm.getApplication<Application>().contentResolver.query(Uri.parse(uri), arrayOf("_id"), null, null, null)
                ?.use { it.count > 0 } ?: false
        }.getOrDefault(false)
    }
}

internal fun historyInputs(rows: List<ParseRecord>, selected: Set<Long>) =
    rows.filter { it.id in selected }.map { it.url.trim() }
