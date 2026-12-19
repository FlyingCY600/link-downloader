package com.videodl.app

import android.content.ClipboardManager
import android.content.Context
import androidx.compose.foundation.ExperimentalFoundationApi
import androidx.compose.foundation.background
import androidx.compose.foundation.combinedClickable
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp

// ================================================================ 历史页（可按分区筛选）

@Composable
internal fun SearchField(value: String, onChange: (String) -> Unit, hint: String, modifier: Modifier = Modifier,
                        focus: FocusRequester? = null) {
    Row(modifier.clip(RoundedCornerShape(14.dp)).background(P.surface).border(1.dp, P.border, RoundedCornerShape(14.dp))
        .padding(horizontal = 12.dp, vertical = 11.dp), verticalAlignment = Alignment.CenterVertically) {
        LIcon(LineIcons.Search, P.text3, 19.dp)
        Spacer(Modifier.width(10.dp))
        BasicTextField(value = value, onValueChange = onChange, singleLine = true,
            textStyle = TextStyle(fontFamily = Sans, fontSize = 15.sp, color = P.text), cursorBrush = SolidColor(P.accent),
            modifier = Modifier.weight(1f).then(if (focus != null) Modifier.focusRequester(focus) else Modifier),
            decorationBox = { inner -> Box { if (value.isEmpty()) Text(hint, color = P.text4, fontSize = 15.sp, maxLines = 1, overflow = TextOverflow.Ellipsis)
                inner() } })
        if (value.isNotEmpty()) RoundIcon(LineIcons.X, { onChange("") }, size = 24.dp, iconSize = 15.dp)
    }
}

@Composable
internal fun HistoryScreen(vm: MainViewModel, back: () -> Unit, goHome: () -> Unit) {
    var confirmClear by remember { mutableStateOf(false) }
    val section = vm.sections.firstOrNull { it.id == vm.historySection }
    val downloads = vm.historyMode == "downloads"
    val kind = if (downloads) "" else section?.kind ?: vm.historyKind
    val c = vm.counts
    val model = vm.historyModel
    val selection = model.selection
    val picking = selection != null && !downloads
    val leave = { if (picking) model.selection = null else back() }
    androidx.activity.compose.BackHandler(enabled = picking, onBack = leave)
    Column(Modifier.fillMaxSize().statusBarsPadding().navigationBarsPadding().imePadding()) {
        TopBar(if (picking) "已选 ${selection!!.size} 条" else section?.name ?: if (downloads) "已下载的视频" else "历史记录", leave) {
            if (picking) {
                TextButton(onClick = { model.selection = null }) { Text("取消") }
            } else if (section != null) RoundIcon(LineIcons.Edit, { vm.sectionEditor = SectionEdit(section, null, section.kind) }, size = 44.dp, iconSize = 21.dp)
            else if (if (downloads) vm.history.isNotEmpty() else vm.parses.isNotEmpty())
                RoundIcon(LineIcons.Trash, { confirmClear = true }, size = 44.dp, iconSize = 21.dp)
        }
        SearchField(vm.historySearch, { vm.historySearch = it; vm.loadHistory(it) }, "搜索标题、作者或平台",
            Modifier.padding(horizontal = 16.dp, vertical = 6.dp).fillMaxWidth())
        // 筛选：全部 / 视频 / 网盘 是解析记录，「已下载的视频」是下载记录；选了网盘或已下载后再列出对应的分区
        val group = if (downloads) "video" else if (kind == "pan") "pan" else ""
        val picked = when {
            section != null -> 4 + vm.sections.filter { it.kind == group }.indexOfFirst { it.id == section.id }
            downloads -> 3
            else -> listOf("", "video", "pan").indexOf(kind).coerceAtLeast(0)
        }
        val chips = rememberLazyListState()
        val before = with(LocalDensity.current) { 56.dp.roundToPx() }
        LaunchedEffect(picked, group) {            // 选中的那个在屏幕外、被边缘切掉一半：滚进来
            withFrameNanos { }
            val area = chips.layoutInfo
            val at = area.visibleItemsInfo.firstOrNull { it.index == picked }
            if (at == null || at.offset < 0 || at.offset + at.size > area.viewportEndOffset - area.afterContentPadding)
                chips.animateScrollToItem(picked, -before)
        }
        LazyRow(state = chips, contentPadding = PaddingValues(horizontal = 16.dp, vertical = 6.dp), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            item { FilterChipRow(LineIcons.List, "全部 ${c.optInt("all")}", !downloads && kind.isEmpty() && section == null) { vm.filterKind("") } }
            item { FilterChipRow(LineIcons.Film, "视频 ${c.optInt("video")}", !downloads && kind == "video") { vm.filterKind("video") } }
            item { FilterChipRow(LineIcons.Folder, "网盘 ${c.optInt("pan")}", !downloads && kind == "pan" && section == null) { vm.filterKind("pan") } }
            item { FilterChipRow(LineIcons.Download, "已下载的视频 ${c.optInt("downloads")}", downloads && section == null) { vm.showDownloads() } }
            if (group.isNotEmpty()) {
                items(vm.sections.filter { it.kind == group }, key = { "f${it.id}" }) { s ->
                    FilterChipRow(LineIcons.named(s.icon), "${s.name} ${s.count}", vm.historySection == s.id) { vm.showSection(s.id) }
                }
                item { FilterChipRow(LineIcons.FolderPlus, "新建分区", false) { vm.sectionEditor = SectionEdit(null, null, group) } }
            }
        }
        if (!downloads && vm.parses.isNotEmpty()) {
            Row(Modifier.fillMaxWidth().padding(horizontal = 16.dp), horizontalArrangement = Arrangement.End) {
                if (picking) {
                    TextButton(enabled = !selection.isNullOrEmpty(), onClick = model::submitSelection) { Text("重新解析（${selection!!.size}）") }
                } else {
                    TextButton(onClick = { model.selection = emptySet() }) { Text("多选解析", color = P.accent) }
                }
            }
        }
        LazyColumn(Modifier.fillMaxSize(), contentPadding = PaddingValues(bottom = 20.dp)) {
            item {
                Text(when {
                    picking -> "勾选要重新解析的记录。切换分类、分区或搜索会清空选择。"
                    section?.kind == "video" -> "这个分区有 ${section.count} 个下载好的视频" + if (section.builtin) "（${section.name} 的视频下载后自动放进来）" else ""
                    section != null -> "这个分区有 ${section.count} 个网盘分享，点一下重新解析" + if (section.builtin) "（解析过的${section.name}分享自动放进来）" else ""
                    downloads -> "共 ${vm.history.size} 个下载好的视频"
                    else -> "共 ${vm.parses.size} 条${mapOf("video" to "视频", "pan" to "网盘分享")[kind] ?: ""}解析记录，点一下重新解析"
                }, fontSize = 12.sp, color = P.text3, modifier = Modifier.padding(start = 22.dp, top = 4.dp, bottom = 4.dp))
            }
            if (downloads) {
                if (vm.history.isEmpty()) item {
                    EmptyState(if (vm.historySearch.isNotEmpty()) "没有找到记录" else if (section != null) "这个分区还没有视频" else "还没有下载好的视频",
                        if (vm.historySearch.isNotEmpty()) "换个关键词试试" else if (section != null) "长按任意视频，选「移至分区」就能放进来"
                        else "视频下载完成后会记录在这里，方便再次打开")
                }
                items(vm.history, key = { "h${it.id}" }) { h -> HistoryRow(h, vm, goHome) }
            } else {
                if (vm.parses.isEmpty()) item {
                    EmptyState(if (vm.historySearch.isNotEmpty()) "没有找到记录" else "还没有解析记录",
                        if (vm.historySearch.isNotEmpty()) "换个关键词试试" else "解析过的视频和网盘分享会记录在这里，点一下就能重新解析")
                }
                items(vm.parses, key = { "q${it.id}" }) { r -> ParseRow(r, vm, goHome) }
            }
        }
    }
    if (confirmClear) VdAlert(
        title = if (downloads) "清空视频下载记录？" else "清空${mapOf("video" to "视频的", "pan" to "网盘分享的")[kind] ?: "全部"}解析记录？",
        text = if (downloads) "只删除记录，不会删除已经下载的视频文件。" else "网盘分区里保存的分享链接也会一起清空。",
        confirm = "清空", danger = true, onConfirm = { confirmClear = false; vm.clearHistory() }, onDismiss = { confirmClear = false })
}

/** 一条解析记录：点一下重新解析，长按出菜单（重命名、移至分区……） */
@OptIn(ExperimentalFoundationApi::class)
@Composable
private fun ParseRow(r: ParseRecord, vm: MainViewModel, goHome: () -> Unit) {
    var menu by remember { mutableStateOf(false) }
    val selection = vm.historyModel.selection
    Row(Modifier.fillMaxWidth().combinedClickable(
        onClick = { if (selection != null) vm.historyModel.toggle(r.id) else { vm.reparse(r.url); goHome() } },
        onLongClick = { if (selection == null) menu = true else vm.historyModel.toggle(r.id) })
        .padding(start = 20.dp, end = 8.dp, top = 12.dp, bottom = 12.dp), verticalAlignment = Alignment.CenterVertically) {
        if (selection != null) Checkbox(r.id in selection, onCheckedChange = null, modifier = Modifier.padding(end = 12.dp))
        Column(Modifier.weight(1f)) {
            Text(r.title, maxLines = 2, overflow = TextOverflow.Ellipsis, fontSize = 15.sp, lineHeight = 20.sp, color = P.text)
            Spacer(Modifier.height(5.dp))
            Row(verticalAlignment = Alignment.CenterVertically) {
                PlatformTag(r.platform)
                Text("  " + listOf(if (r.kind == "pan") "网盘分享" else "", r.info, fmtAgo(r.ts)).filter { it.isNotEmpty() }.joinToString(" · "),
                    fontSize = 12.sp, color = P.text3, maxLines = 1, overflow = TextOverflow.Ellipsis)
            }
        }
        if (selection == null) Box {
            RoundIcon(LineIcons.More, { menu = true }, size = 40.dp, iconSize = 20.dp)
            ParseMenu(r, vm, menu, { menu = false }, goHome)
        }
    }
    Box(Modifier.padding(start = 20.dp, end = 20.dp).fillMaxWidth().height(1.dp).background(P.border))
}

@Composable
private fun ParseMenu(r: ParseRecord, vm: MainViewModel, expanded: Boolean, onDismiss: () -> Unit, goHome: () -> Unit) {
    val ctx = LocalContext.current
    DropdownMenu(expanded, onDismiss, containerColor = P.surface, shape = RoundedCornerShape(14.dp)) {
        MenuItem(LineIcons.Refresh, "重新解析") { onDismiss(); vm.reparse(r.url); goHome() }
        if (r.kind != "pan" && commentSupported(r.url)) MenuItem(LineIcons.Chat, "抓取评论") { onDismiss(); vm.openComments(r.url, r.title) }
        MenuItem(LineIcons.Edit, "重命名") { onDismiss(); vm.renamingParse = r }
        if (r.kind == "pan") MenuItem(LineIcons.FolderMove, "移至分区") { onDismiss(); vm.movingParse = r }
        MenuItem(LineIcons.Copy, "复制链接") {
            onDismiss()
            (ctx.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager)
                .setPrimaryClip(android.content.ClipData.newPlainText("link", r.url))
            vm.toast("已复制链接")
        }
        MenuItem(LineIcons.Trash, "删除记录", P.err) { onDismiss(); vm.deleteParse(r) }
    }
}

@Composable
private fun FilterChipRow(icon: androidx.compose.ui.graphics.vector.ImageVector, text: String, selected: Boolean, onClick: () -> Unit) {
    Row(Modifier.clip(CircleShape).background(if (selected) P.tintAccent else Color.Transparent)
        .border(1.dp, if (selected) P.accent.copy(alpha = 0.4f) else P.borderStrong, CircleShape)
        .clickable(onClick = onClick).padding(horizontal = 12.dp, vertical = 7.dp), verticalAlignment = Alignment.CenterVertically) {
        LIcon(icon, if (selected) P.accent else P.text2, 16.dp)
        Spacer(Modifier.width(6.dp))
        Text(text, fontSize = 14.sp, color = if (selected) P.accent else P.text2, maxLines = 1)
    }
}

@OptIn(ExperimentalFoundationApi::class)
@Composable
private fun HistoryRow(h: HistoryRecord, vm: MainViewModel, goHome: () -> Unit) {
    val ctx = LocalContext.current
    var menu by remember { mutableStateOf(false) }
    Row(Modifier.fillMaxWidth().combinedClickable(onClick = { if (h.exists) openRecord(ctx, h, vm) else menu = true },
        onLongClick = { menu = true }).padding(start = 20.dp, end = 8.dp, top = 12.dp, bottom = 12.dp),
        verticalAlignment = Alignment.CenterVertically) {
        Column(Modifier.weight(1f)) {
            Text(h.title, maxLines = 2, overflow = TextOverflow.Ellipsis, fontSize = 15.sp, lineHeight = 20.sp,
                color = if (h.exists) P.text else P.text3)
            Spacer(Modifier.height(5.dp))
            Row(verticalAlignment = Alignment.CenterVertically) {
                PlatformTag(h.platform)
                val cloudText = vm.cloud.status("rec:${h.id}")?.first
                Text("  " + listOf(h.quality, fmtSize(h.size), fmtAgo(h.ts)).filter { it.isNotEmpty() }.joinToString(" · ") +
                    (if (!h.exists) " · 文件已删除" else "") + (cloudText?.let { " · $it" } ?: ""),
                    fontSize = 12.sp, color = P.text3, maxLines = 1, overflow = TextOverflow.Ellipsis)
            }
        }
        Box {
            RoundIcon(LineIcons.More, { menu = true }, size = 40.dp, iconSize = 20.dp)
            RecordMenu(h, vm, menu, { menu = false }, goHome)
        }
    }
    Box(Modifier.padding(start = 20.dp, end = 20.dp).fillMaxWidth().height(1.dp).background(P.border))
}

// ================================================================ 搜索（侧边栏右上角的放大镜，像 Claude 手机版）

@OptIn(ExperimentalFoundationApi::class)
@Composable
internal fun SearchScreen(vm: MainViewModel, back: () -> Unit, onSection: (Long) -> Unit, goHome: () -> Unit) {
    val ctx = LocalContext.current
    val focus = remember { FocusRequester() }
    LaunchedEffect(Unit) {
        vm.search("")
        runCatching { focus.requestFocus() }
    }
    val q = vm.searchQuery.trim()
    val secs = if (q.isEmpty()) emptyList() else vm.sections.filter { q.lowercase() in it.name.lowercase() }
    Column(Modifier.fillMaxSize().statusBarsPadding().navigationBarsPadding().imePadding()) {
        Row(Modifier.fillMaxWidth().padding(start = 6.dp, end = 14.dp, top = 6.dp, bottom = 6.dp), verticalAlignment = Alignment.CenterVertically) {
            RoundIcon(LineIcons.ArrowLeft, back, size = 44.dp, iconSize = 22.dp, tint = P.text)
            Spacer(Modifier.width(4.dp))
            SearchField(vm.searchQuery, { vm.search(it) }, "搜索解析记录、下载好的视频和分区", Modifier.weight(1f), focus)
        }
        LazyColumn(Modifier.fillMaxSize(), contentPadding = PaddingValues(bottom = 20.dp)) {
            if (secs.isNotEmpty()) {
                item { SearchHeader("分区") }
                items(secs, key = { "ss${it.id}" }) { s ->
                    SearchItem(LineIcons.named(s.icon), s.name, if (s.kind == "pan") "${s.count} 个网盘分享" else "${s.count} 个视频",
                        onClick = { onSection(s.id) })
                }
            }
            if (vm.searchParses.isNotEmpty()) item { SearchHeader(if (q.isEmpty()) "最近解析" else "解析记录") }
            items(vm.searchParses, key = { "sp${it.id}" }) { r ->
                var menu by remember { mutableStateOf(false) }
                val sec = vm.sections.firstOrNull { it.id == r.sectionId }
                Box {
                    SearchItem(if (sec != null) LineIcons.named(sec.icon) else if (r.kind == "pan") LineIcons.Folder else LineIcons.Film, r.title,
                        listOf(if (r.kind == "pan") "网盘分享" else r.platform, r.info, fmtAgo(r.ts), "点击重新解析")
                            .filter { it.isNotEmpty() }.joinToString(" · "),
                        onClick = { vm.reparse(r.url); goHome() }, onLongClick = { menu = true })
                    ParseMenu(r, vm, menu, { menu = false }, goHome)
                }
            }
            if (vm.searchParses.isEmpty() && vm.searchResults.isEmpty()) item {
                EmptyState(if (q.isEmpty()) "还没有解析记录" else "没有找到相关的记录",
                    if (q.isEmpty()) "解析过的视频和网盘分享会出现在这里" else "换个关键词试试")
            }
            if (vm.searchResults.isNotEmpty()) item { SearchHeader("已下载的视频") }
            items(vm.searchResults, key = { "sr${it.id}" }) { h ->
                var menu by remember { mutableStateOf(false) }
                val sec = vm.sections.firstOrNull { it.id == h.sectionId }
                Box {
                    SearchItem(if (sec != null) LineIcons.named(sec.icon) else LineIcons.Film, h.title,
                        listOf(h.quality, sec?.name ?: h.platform, fmtAgo(h.ts), if (h.exists) "" else "文件已删除")
                            .filter { it.isNotEmpty() }.joinToString(" · "),
                        onClick = { openRecord(ctx, h, vm) }, onLongClick = { menu = true })
                    RecordMenu(h, vm, menu, { menu = false }, goHome)
                }
            }
        }
    }
}

@Composable
private fun SearchHeader(text: String) {
    Text(text, fontSize = 13.sp, fontWeight = FontWeight.SemiBold, color = P.text3,
        modifier = Modifier.padding(start = 22.dp, top = 14.dp, bottom = 4.dp))
}

@OptIn(ExperimentalFoundationApi::class)
@Composable
private fun SearchItem(icon: androidx.compose.ui.graphics.vector.ImageVector, title: String, meta: String,
                       onClick: () -> Unit, onLongClick: (() -> Unit)? = null) {
    Row(Modifier.fillMaxWidth().padding(horizontal = 10.dp).clip(RoundedCornerShape(12.dp))
        .combinedClickable(onClick = onClick, onLongClick = onLongClick).padding(horizontal = 12.dp, vertical = 11.dp),
        verticalAlignment = Alignment.CenterVertically) {
        LIcon(icon, P.text2, 22.dp)
        Spacer(Modifier.width(14.dp))
        Column(Modifier.weight(1f)) {
            Text(title, fontSize = 15.sp, color = P.text, maxLines = 1, overflow = TextOverflow.Ellipsis)
            if (meta.isNotEmpty()) Text(meta, fontSize = 12.sp, color = P.text3, maxLines = 1, overflow = TextOverflow.Ellipsis)
        }
    }
}

// ================================================================ 重命名 / 移至分区 / 编辑分区

@Composable
internal fun RenameDialog(h: HistoryRecord, vm: MainViewModel) {
    var name by remember(h.id) { mutableStateOf(h.title) }
    AlertDialog(onDismissRequest = { vm.renaming = null }, containerColor = P.surface, shape = RoundedCornerShape(22.dp),
        title = { Text("重命名", color = P.text, fontSize = 18.sp) },
        text = {
            FitAboveKeyboard()
            Column(Modifier.verticalScroll(rememberScrollState())) {
                Text("只改 App 里显示的名字，不会改动手机里的视频文件。留空 = 恢复成视频原标题。", fontSize = 13.sp, color = P.text3,
                    lineHeight = 19.sp)
                Spacer(Modifier.height(12.dp))
                OutlinedTextField(name, { name = it }, singleLine = true, shape = RoundedCornerShape(12.dp),
                    placeholder = { Text(h.origTitle, maxLines = 1) })
            }
        },
        confirmButton = { TextButton(onClick = { vm.renameRecord(h, name); vm.renaming = null }) { Text("保存", color = P.accent) } },
        dismissButton = { TextButton(onClick = { vm.renaming = null }) { Text("取消", color = P.text2) } })
}

@Composable
internal fun MoveDialog(h: HistoryRecord, vm: MainViewModel) {
    AlertDialog(onDismissRequest = { vm.moving = null }, containerColor = P.surface, shape = RoundedCornerShape(22.dp),
        title = { Text("移至分区", color = P.text, fontSize = 18.sp) },
        text = {
            Column(Modifier.verticalScroll(rememberScrollState())) {
                Text(h.title, fontSize = 13.sp, color = P.text3, maxLines = 2, overflow = TextOverflow.Ellipsis)
                Spacer(Modifier.height(8.dp))
                vm.sections.filter { it.kind == "video" }.forEach { s ->
                    val here = s.id == h.sectionId
                    Row(Modifier.fillMaxWidth().clip(RoundedCornerShape(12.dp)).background(if (here) P.selected else Color.Transparent)
                        .clickable(enabled = !here) { vm.moveRecord(h, s.id); vm.moving = null }
                        .padding(horizontal = 10.dp, vertical = 11.dp), verticalAlignment = Alignment.CenterVertically) {
                        LIcon(LineIcons.named(s.icon), P.text2, 21.dp)
                        Spacer(Modifier.width(14.dp))
                        Text(s.name, fontSize = 16.sp, color = P.text, modifier = Modifier.weight(1f))
                        if (here) Text("当前", fontSize = 13.sp, color = P.text3)
                    }
                }
                Box(Modifier.padding(vertical = 6.dp).fillMaxWidth().height(1.dp).background(P.border))
                Row(Modifier.fillMaxWidth().clip(RoundedCornerShape(12.dp))
                    .clickable { vm.moving = null; vm.sectionEditor = SectionEdit(null, h, "video") }
                    .padding(horizontal = 10.dp, vertical = 11.dp), verticalAlignment = Alignment.CenterVertically) {
                    LIcon(LineIcons.FolderPlus, P.text2, 21.dp)
                    Spacer(Modifier.width(14.dp))
                    Text("新建分区…", fontSize = 16.sp, color = P.text)
                }
                if (h.sectionId >= 0) Row(Modifier.fillMaxWidth().clip(RoundedCornerShape(12.dp))
                    .clickable { vm.moveRecord(h, -1); vm.moving = null }
                    .padding(horizontal = 10.dp, vertical = 11.dp), verticalAlignment = Alignment.CenterVertically) {
                    LIcon(LineIcons.X, P.text2, 21.dp)
                    Spacer(Modifier.width(14.dp))
                    Text("移出分区", fontSize = 16.sp, color = P.text)
                }
            }
        },
        confirmButton = { TextButton(onClick = { vm.moving = null }) { Text("取消", color = P.text2) } })
}

@Composable
internal fun ParseRenameDialog(r: ParseRecord, vm: MainViewModel) {
    var name by remember(r.id) { mutableStateOf(r.title) }
    AlertDialog(onDismissRequest = { vm.renamingParse = null }, containerColor = P.surface, shape = RoundedCornerShape(22.dp),
        title = { Text("重命名", color = P.text, fontSize = 18.sp) },
        text = {
            FitAboveKeyboard()
            Column(Modifier.verticalScroll(rememberScrollState())) {
                Text("只改 App 里显示的名字。留空 = 恢复成原来的标题。", fontSize = 13.sp, color = P.text3, lineHeight = 19.sp)
                Spacer(Modifier.height(12.dp))
                OutlinedTextField(name, { name = it }, singleLine = true, shape = RoundedCornerShape(12.dp),
                    placeholder = { Text(r.origTitle, maxLines = 1) })
            }
        },
        confirmButton = { TextButton(onClick = { vm.renameParse(r, name); vm.renamingParse = null }) { Text("保存", color = P.accent) } },
        dismissButton = { TextButton(onClick = { vm.renamingParse = null }) { Text("取消", color = P.text2) } })
}

@Composable
internal fun ParseMoveDialog(r: ParseRecord, vm: MainViewModel) {
    AlertDialog(onDismissRequest = { vm.movingParse = null }, containerColor = P.surface, shape = RoundedCornerShape(22.dp),
        title = { Text("移至分区", color = P.text, fontSize = 18.sp) },
        text = {
            Column(Modifier.verticalScroll(rememberScrollState())) {
                Text(r.title, fontSize = 13.sp, color = P.text3, maxLines = 2, overflow = TextOverflow.Ellipsis)
                Spacer(Modifier.height(8.dp))
                vm.sections.filter { it.kind == "pan" }.forEach { s ->
                    val here = s.id == r.sectionId
                    Row(Modifier.fillMaxWidth().clip(RoundedCornerShape(12.dp)).background(if (here) P.selected else Color.Transparent)
                        .clickable(enabled = !here) { vm.moveParse(r, s.id); vm.movingParse = null }
                        .padding(horizontal = 10.dp, vertical = 11.dp), verticalAlignment = Alignment.CenterVertically) {
                        LIcon(LineIcons.named(s.icon), P.text2, 21.dp)
                        Spacer(Modifier.width(14.dp))
                        Text(s.name, fontSize = 16.sp, color = P.text, modifier = Modifier.weight(1f))
                        if (here) Text("当前", fontSize = 13.sp, color = P.text3)
                    }
                }
                Box(Modifier.padding(vertical = 6.dp).fillMaxWidth().height(1.dp).background(P.border))
                Row(Modifier.fillMaxWidth().clip(RoundedCornerShape(12.dp))
                    .clickable { vm.movingParse = null; vm.sectionEditor = SectionEdit(null, null, "pan", r) }
                    .padding(horizontal = 10.dp, vertical = 11.dp), verticalAlignment = Alignment.CenterVertically) {
                    LIcon(LineIcons.FolderPlus, P.text2, 21.dp)
                    Spacer(Modifier.width(14.dp))
                    Text("新建分区…", fontSize = 16.sp, color = P.text)
                }
                if (r.sectionId >= 0) Row(Modifier.fillMaxWidth().clip(RoundedCornerShape(12.dp))
                    .clickable { vm.moveParse(r, -1); vm.movingParse = null }
                    .padding(horizontal = 10.dp, vertical = 11.dp), verticalAlignment = Alignment.CenterVertically) {
                    LIcon(LineIcons.X, P.text2, 21.dp)
                    Spacer(Modifier.width(14.dp))
                    Text("移出分区", fontSize = 16.sp, color = P.text)
                }
            }
        },
        confirmButton = { TextButton(onClick = { vm.movingParse = null }) { Text("取消", color = P.text2) } })
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
internal fun SectionDialog(edit: SectionEdit, vm: MainViewModel) {
    val s = edit.section
    var name by remember(edit) { mutableStateOf(s?.name ?: "") }
    var icon by remember(edit) { mutableStateOf(s?.icon?.takeIf { it in LineIcons.sectionIcons } ?: "folder") }
    var confirmDelete by remember { mutableStateOf(false) }
    AlertDialog(onDismissRequest = { vm.sectionEditor = null }, containerColor = P.surface, shape = RoundedCornerShape(22.dp),
        title = {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text(if (s == null) (if (edit.kind == "pan") "新建网盘分区" else "新建视频分区") else if (s.builtin) "重命名分区" else "编辑分区",
                    color = P.text, fontSize = 18.sp, maxLines = 1, softWrap = false)
                // 新建时：标题右边「已移除 N」，点开把从侧边栏移除过的分区放回来
                val hidden = if (s == null) vm.sections.filter { it.kind == edit.kind && it.hidden } else emptyList()
                if (hidden.isNotEmpty()) {
                    var restore by remember { mutableStateOf(false) }
                    Spacer(Modifier.weight(1f))
                    Box {
                        TextButton(onClick = { restore = true }) { Text("已移除 ${hidden.size}", fontSize = 14.sp, color = P.text3) }
                        DropdownMenu(restore, { restore = false }, containerColor = P.surface, shape = RoundedCornerShape(14.dp)) {
                            Text("点一下放回侧边栏", fontSize = 12.sp, color = P.text3,
                                modifier = Modifier.padding(horizontal = 16.dp, vertical = 6.dp))
                            hidden.forEach { h -> MenuItem(LineIcons.named(h.icon), h.name) { restore = false; vm.hideSection(h, false) } }
                        }
                    }
                }
            }
        },
        text = {
            FitAboveKeyboard()
            Column(Modifier.verticalScroll(rememberScrollState())) {
                OutlinedTextField(name, { name = it.take(20) }, singleLine = true, shape = RoundedCornerShape(12.dp),
                    placeholder = { Text("例如：收藏、学习、音乐、动漫") })
                if (s?.builtin == true) {
                    Spacer(Modifier.height(10.dp))
                    Text(if (s.kind == "pan") "解析过的${s.name}分享会自动放进这个分区。" else "${s.name} 的视频下载后会自动放进这个分区。",
                        fontSize = 13.sp, color = P.text3)
                    TextButton(onClick = { vm.hideSection(s); vm.sectionEditor = null; if (vm.historySection == s.id) vm.showSection(-1) },
                        modifier = Modifier.padding(top = 6.dp)) {
                        Text("从侧边栏移除（不用这个平台时）", color = P.err)
                    }
                } else {
                    Spacer(Modifier.height(14.dp))
                    Text("图标", fontSize = 13.sp, color = P.text3)
                    Spacer(Modifier.height(8.dp))
                    FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                        LineIcons.sectionIcons.forEach { k ->
                            Box(Modifier.size(44.dp).clip(RoundedCornerShape(12.dp))
                                .background(if (k == icon) P.selected else Color.Transparent)
                                .clickable { icon = k }, contentAlignment = Alignment.Center) {
                                LIcon(LineIcons.named(k), if (k == icon) P.text else P.text3, 22.dp)
                            }
                        }
                    }
                }
                if (s != null && !s.builtin) TextButton(onClick = { confirmDelete = true }, modifier = Modifier.padding(top = 6.dp)) {
                    Text("删除这个分区", color = P.err)
                }
            }
        },
        confirmButton = {
            TextButton(enabled = name.isNotBlank(), onClick = {
                if (s == null) vm.createSection(name, icon, edit.moveIn, edit.kind, edit.moveParse) else vm.updateSection(s, name, icon)
                vm.sectionEditor = null
            }) { Text(if (s == null) "创建" else "保存", color = if (name.isNotBlank()) P.accent else P.text4) }
        },
        dismissButton = { TextButton(onClick = { vm.sectionEditor = null }) { Text("取消", color = P.text2) } })
    if (confirmDelete && s != null) VdAlert("删除分区「${s.name}」？", "里面的记录不会被删除，会回到所属平台的分区。", "删除", danger = true,
        onConfirm = { confirmDelete = false; vm.deleteSection(s); vm.sectionEditor = null; vm.showSection(-1) },
        onDismiss = { confirmDelete = false })
}
