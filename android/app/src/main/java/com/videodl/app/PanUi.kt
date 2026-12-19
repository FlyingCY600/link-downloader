package com.videodl.app

import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.media.MediaScannerConnection
import android.net.Uri
import android.os.Environment
import android.os.Handler
import android.os.Looper
import android.provider.MediaStore
import android.webkit.MimeTypeMap
import androidx.compose.animation.animateContentSize
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.FilterQuality
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.text.TextLayoutResult
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.TextUnit
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.delay
import java.io.File

// ================================================================ 小部件

/** 卡片左边的网盘「封面」：浅灰圆角底 + 网盘 logo（单色，跟着主题变）；打开分享时星芒在转 */
@Composable
fun ProviderTile(provider: String, w: Dp, h: Dp, busy: Boolean = false) {
    Box(Modifier.size(width = w, height = h).clip(RoundedCornerShape(10.dp)).background(P.subtle)
        .border(1.dp, P.border, RoundedCornerShape(10.dp)), contentAlignment = Alignment.Center) {
        if (busy) Spark(30.dp, busy = true)
        else LIcon(LineIcons.named(PAN_LOGOS[provider] ?: "folder"), P.text3, h * 0.42f)
    }
}

@Composable
private fun PanMenuItem(icon: androidx.compose.ui.graphics.vector.ImageVector, text: String, color: Color = P.text, onClick: () -> Unit) {
    DropdownMenuItem(text = { Text(text, color = color, fontSize = 15.sp) }, onClick = onClick,
        leadingIcon = { LIcon(icon, if (color == P.text) P.text2 else color, 19.dp) })
}

private fun fileIcon(name: String, isDir: Boolean = false) = when {
    isDir -> LineIcons.Folder
    else -> when (name.substringAfterLast('.', "").lowercase()) {
        "mp4", "mkv", "avi", "mov", "wmv", "flv", "webm", "m4v", "ts", "rmvb", "mpg" -> LineIcons.Film
        "mp3", "flac", "wav", "aac", "m4a", "ogg", "ape", "opus" -> LineIcons.Music
        "jpg", "jpeg", "png", "gif", "bmp", "webp", "heic", "psd" -> LineIcons.Image
        "zip", "rar", "7z", "tar", "gz", "iso", "exe", "apk", "dmg" -> LineIcons.Cube
        "pdf", "epub", "mobi", "azw3" -> LineIcons.Book
        else -> LineIcons.FileText
    }
}

/** 文字被省略了吗（一行放不下 / 超过最多行数） */
private fun TextLayoutResult.isCut() = hasVisualOverflow || (lineCount > 0 && isLineEllipsized(lineCount - 1))

/**
 * 文件名：收起时只占一行，放不下时用「…」省略；展开时显示完整的名字（换成几行，外面用 animateContentSize 让高度平滑变化）。
 * 文件 [middle]：省略中间，开头和结尾的编号（如「（一）」「第3章」）、扩展名都看得见；
 * 文件夹：省略结尾（文件夹名开头最要紧，结尾多是「官方简体中文」这类大家都一样的字）。
 * [onCut] 报告收起时是不是被省略了（被省略了才可以点开）。
 */
@Composable
private fun NameText(name: String, open: Boolean, onCut: (Boolean) -> Unit, modifier: Modifier = Modifier,
                     middle: Boolean = true, fontSize: TextUnit = 14.sp, lineHeight: TextUnit = 20.sp, color: Color = P.text) {
    Text(name, fontSize = fontSize, lineHeight = lineHeight, color = color,
        maxLines = if (open) Int.MAX_VALUE else 1,
        overflow = if (open) TextOverflow.Clip else if (middle) TextOverflow.MiddleEllipsis else TextOverflow.Ellipsis,
        onTextLayout = { if (!open) onCut(it.isCut()) },
        modifier = modifier)
}

/** 卡片标题：平时最多 [lines] 行；被省略了的话点一下展开成完整的，再点收起 */
@Composable
private fun FoldTitle(text: String, lines: Int, fontSize: TextUnit, lineHeight: TextUnit, color: Color,
                      fontWeight: FontWeight = FontWeight.Normal) {
    var open by remember(text) { mutableStateOf(false) }
    var cut by remember(text) { mutableStateOf(false) }
    Text(text, maxLines = if (open) Int.MAX_VALUE else lines, overflow = TextOverflow.Ellipsis, fontSize = fontSize,
        lineHeight = lineHeight, fontWeight = fontWeight, color = color,
        onTextLayout = { if (!open) cut = it.isCut() },
        modifier = Modifier.animateContentSize().clip(RoundedCornerShape(6.dp))
            .clickable(enabled = cut || open) { open = !open })
}

/** 文件树里一行的高度（勾选框的大小）；名字和大小上下各留一点，让第一行文字和勾选框对齐，展开后多出来的行往下排 */
private val ROW_H = 40.dp

@Composable
private fun rowPad(lineHeight: TextUnit): Dp = with(LocalDensity.current) { ((ROW_H - lineHeight.toDp()) / 2).coerceAtLeast(0.dp) }

/** 打开下载好的网盘文件：先让系统登记到媒体库，再用对应的 App 打开 */
fun openPanFile(ctx: Context, path: String, vm: MainViewModel) {
    if (!File(path).exists()) { vm.toast("文件已被移动或删除"); return }
    val mime = MimeTypeMap.getSingleton().getMimeTypeFromExtension(path.substringAfterLast('.', "").lowercase()) ?: "*/*"
    val main = Handler(Looper.getMainLooper())
    MediaScannerConnection.scanFile(ctx, arrayOf(path), arrayOf(mime)) { _, uri ->
        main.post {
            if (uri == null) { vm.toast("文件在「下载/${path.substringAfter("/Download/")}」"); return@post }
            runCatching {
                ctx.startActivity(Intent(Intent.ACTION_VIEW).setDataAndType(uri, mime)
                    .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK))
            }.onFailure { vm.toast("没有能打开这个文件的应用") }
        }
    }
}

/** 打开系统的「下载」文件夹（网盘文件在「下载/链接解析下载器/网盘」里） */
fun openDownloads(ctx: Context, vm: MainViewModel) {
    runCatching {
        ctx.startActivity(Intent(android.app.DownloadManager.ACTION_VIEW_DOWNLOADS).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
    }.onFailure { vm.toast("文件在「下载/${Storage.FOLDER}/网盘」") }
}

// ================================================================ 首页：一个网盘分享

@Composable
fun PanShareCard(s: PanShare, vm: MainViewModel) {
    val pan = vm.pan
    CardBox(padding = 12.dp) {
        Row {
            ProviderTile(s.provider, 124.dp, 70.dp, busy = s.state == "opening")
            Spacer(Modifier.width(12.dp))
            Column(Modifier.weight(1f)) {
                FoldTitle(s.title, 2, 15.sp, 20.sp, if (s.state == "list") P.text else P.text3,
                    if (s.state == "list") FontWeight.SemiBold else FontWeight.Normal)
                Spacer(Modifier.height(5.dp))
                when (s.state) {
                    "opening" -> Text(if (s.provider == "torrent") "正在找种子信息，一般几秒，最多等 3 分钟…" else "正在打开分享…",
                        color = P.text3, fontSize = 13.sp)
                    "error" -> Unit
                    "password" -> Text(if (s.pwdWrong) "${s.pwdLabel}不对，请重新输入" else "这个分享需要${s.pwdLabel}",
                        color = if (s.pwdWrong) P.err else P.text3, fontSize = 13.sp)
                    else -> TagLine(s.name) {
                        val files = s.roots.filter { !it.isDir }
                        val dirs = s.roots.size - files.size
                        val size = files.sumOf { maxOf(0L, it.size) }
                        listOfNotNull(if (dirs > 0) "$dirs 个文件夹" else null,
                            if (files.isNotEmpty()) "${files.size} 个文件" else null, fmtSize(size).ifEmpty { null })
                            .joinToString(" · ").ifEmpty { "分享是空的" }
                    }
                }
            }
        }
        if (s.state == "error") ErrorNote(s.error)
        when (s.state) {
            "password" -> {
                var pwd by remember(s) { mutableStateOf("") }
                Row(Modifier.fillMaxWidth().padding(top = 10.dp), verticalAlignment = Alignment.CenterVertically) {
                    OutlinedTextField(pwd, { pwd = it.take(64) }, singleLine = true, shape = RoundedCornerShape(12.dp),
                        placeholder = { Text(s.pwdLabel) }, modifier = Modifier.weight(1f))
                    Spacer(Modifier.width(8.dp))
                    PrimaryButton("确定", enabled = pwd.isNotBlank()) { pan.open(s, pwd.trim()) }
                }
                Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.End) {
                    TextButton(onClick = { pan.remove(s) }) { Text("移除", color = P.text3) }
                }
            }
            "error" -> Row(Modifier.fillMaxWidth().padding(top = 8.dp), horizontalArrangement = Arrangement.End,
                verticalAlignment = Alignment.CenterVertically) {
                TextButton(onClick = { pan.remove(s) }) { Text("移除", color = P.text3) }
                OutlineButton("重试", icon = LineIcons.Refresh) { pan.open(s) }
            }
            "opening" -> Row(Modifier.fillMaxWidth().padding(top = 4.dp), horizontalArrangement = Arrangement.End) {
                TextButton(onClick = { pan.remove(s) }) { Text("移除", color = P.text3) }
            }
            "list" -> PanShareBody(s, vm)
        }
        // 这个分享的下载进度（每点一次下载一行）
        s.batchIds.mapNotNull { id -> pan.batches.firstOrNull { it.id == id } }.forEach { PanBatchLine(it, vm) }
    }
}

/** 网盘名标签 + 「3 个文件 · 1.2 GB」。手机字体调大了、一行放不下时，后面这段整个换到下一行（省略掉的话看不到大小） */
@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun TagLine(name: String, info: @Composable () -> String) {
    FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
        PlatformTag(name)
        Text(info(), color = P.text3, fontSize = 12.sp, maxLines = 1, overflow = TextOverflow.Ellipsis,
            modifier = Modifier.align(Alignment.CenterVertically))
    }
}

@Composable
internal fun RepeatBatchDialog(batch: String, title: String, close: () -> Unit, repeat: (String) -> Unit) {
    if (batch.isEmpty()) return
    AlertDialog(onDismissRequest = close, containerColor = P.surface, shape = RoundedCornerShape(22.dp),
        title = { Text("这批文件已经加入下载列表", color = P.text, fontSize = 18.sp) },
        text = { Text("「$title」可以在「下载」页查看进度、继续或重试。再下一份会新建任务，原任务和文件都会保留。",
            color = P.text2, fontSize = 14.sp, lineHeight = 21.sp) },
        confirmButton = { TextButton(onClick = { close(); repeat(batch) }) { Text("再下一份", color = P.accent) } },
        dismissButton = { TextButton(onClick = close) { Text("取消", color = P.text2) } })
}

@Composable
private fun PanShareBody(s: PanShare, vm: MainViewModel) {
    val pan = vm.pan
    RepeatBatchDialog(s.repeatBatch, s.title, { s.repeatBatch = "" }) { pan.download(s, it) }
    if (s.note.isNotEmpty()) {
        Row(Modifier.fillMaxWidth().padding(top = 10.dp)) {
            LIcon(LineIcons.Alert, P.warn, 15.dp, Modifier.padding(top = 2.dp))
            Spacer(Modifier.width(6.dp))
            Text(s.note, color = P.text2, fontSize = 13.sp, lineHeight = 18.sp)
        }
        if (s.provider in PAN_LOGIN_PROVIDERS) Row(Modifier.fillMaxWidth().padding(top = 8.dp), horizontalArrangement = Arrangement.End) {
            PrimaryButton("扫码登录${s.name}", icon = LineIcons.User) { pan.startLogin(s.provider) }
        }
    }
    val single = s.roots.size == 1 && !s.roots[0].isDir
    val picked = pan.picked(s)
    if (!single && s.roots.isNotEmpty()) {
        Spacer(Modifier.height(10.dp))
        // 文件多 / 有文件夹时可以按文件名搜（没点开过的文件夹第一次搜的时候一起读出来）
        val searching = s.q.isNotEmpty()
        if (s.roots.any { it.isDir } || s.roots.size > 15) {
            SearchField(s.query, { pan.search(s, it) }, "搜索文件名", Modifier.fillMaxWidth())
            if (searching) {
                val n = pan.hitCount(s)
                Row(Modifier.fillMaxWidth().padding(top = 2.dp), verticalAlignment = Alignment.CenterVertically) {
                    Text(if (s.treeLoading) "找到 $n 个，${s.treeNote}"
                         else (if (n > 0) "找到 $n 个" else "没有找到") + if (s.treeNote.isNotEmpty()) "（${s.treeNote}）" else "",
                        fontSize = 12.sp, color = P.text3, lineHeight = 16.sp, modifier = Modifier.weight(1f))
                    if (n > 0) TextButton(onClick = { pan.selectOnly(s) }) { Text("只选这些", color = P.brand, fontSize = 13.sp) }
                }
            } else Spacer(Modifier.height(4.dp))
        }
        val hits = if (searching) pan.matches(s) else emptyList()
        val allOn = if (searching) hits.isNotEmpty() && hits.all { it.state == androidx.compose.ui.state.ToggleableState.On }
            else s.roots.all { it.state == androidx.compose.ui.state.ToggleableState.On }
        Row(verticalAlignment = Alignment.CenterVertically, modifier = Modifier.fillMaxWidth()) {
            Row(Modifier.clip(RoundedCornerShape(8.dp)).clickable { pan.setAll(s, !allOn) }.padding(end = 8.dp),
                verticalAlignment = Alignment.CenterVertically) {
                Checkbox(allOn, { pan.setAll(s, it) }, colors = checkColors())
                Text(if (searching) "全选搜到的" else "全选", fontSize = 14.sp, color = P.text)
            }
            Spacer(Modifier.weight(1f))
            val files = picked.filter { !it.isDir }
            val dirs = picked.size - files.size
            val size = files.sumOf { maxOf(0L, it.size) }
            Text(if (picked.isEmpty()) "还没有选择" else "已选 " + listOfNotNull(
                if (files.isNotEmpty()) "${files.size} 个文件" + (if (size > 0) "（${fmtSize(size)}）" else "") else null,
                if (dirs > 0) "$dirs 个文件夹" else null).joinToString("、"), fontSize = 12.sp, color = P.text3)
        }
        val rows = pan.visible(s)
        Column(Modifier.fillMaxWidth().clip(RoundedCornerShape(12.dp)).border(1.dp, P.border, RoundedCornerShape(12.dp))
            .padding(vertical = 4.dp)) {
            var limit by remember(s) { mutableIntStateOf(200) }
            rows.take(limit).forEach { n -> key(n) { PanTreeRow(s, n, vm) } }
            if (rows.size > limit) TextButton(onClick = { limit += 500 }, modifier = Modifier.align(Alignment.CenterHorizontally)) {
                Text("还有 ${rows.size - limit} 项，显示更多", color = P.text2)
            }
        }
    }
    if (s.provider in PAN_STAGE_PROVIDERS && s.note.isEmpty()) {
        // 夸克、百度非会员的大文件要先临时转存到自己网盘：下载前就说清楚还放不放得下
        val want by remember(s) { derivedStateOf { pan.pickedSizes(s) } }
        LaunchedEffect(s.session, want, s.stageAgain) {
            delay(250)          // 连着勾好几个时只问最后一次
            pan.askStage(s, want.first, want.second)
        }
        if (s.stage.isNotEmpty()) Row(Modifier.fillMaxWidth().padding(top = 10.dp)) {
            LIcon(if (s.stageWarn) LineIcons.Alert else LineIcons.Info, if (s.stageWarn) P.warn else P.text3, 15.dp,
                Modifier.padding(top = 2.dp))
            Spacer(Modifier.width(6.dp))
            Text(s.stage, color = if (s.stageWarn) P.text2 else P.text3, fontSize = 13.sp, lineHeight = 18.sp)
        }
        if (s.stage.isNotEmpty() && s.stageLogin) Row(Modifier.fillMaxWidth().padding(top = 8.dp), horizontalArrangement = Arrangement.End) {
            OutlineButton("登录 ${s.name}", icon = LineIcons.User) { pan.startLogin(s.provider) }
        }
    }
    Row(Modifier.fillMaxWidth().padding(top = 10.dp), verticalAlignment = Alignment.CenterVertically) {
        RoundIcon(LineIcons.X, { pan.remove(s) }, size = 38.dp, iconSize = 19.dp)
        Spacer(Modifier.width(6.dp))
        Text(if (s.adding) s.addNote else "", fontSize = 12.sp, color = P.brand, maxLines = 2, overflow = TextOverflow.Ellipsis,
            modifier = Modifier.weight(1f))
        Spacer(Modifier.width(6.dp))
        PrimaryButton("下载", icon = LineIcons.Download, enabled = picked.isNotEmpty() && !s.adding && s.note.isEmpty() && !s.stageBlocked) {
            pan.download(s)
        }
    }
}

@Composable
private fun checkColors() = CheckboxDefaults.colors(checkedColor = P.primary, checkmarkColor = P.onPrimary,
    uncheckedColor = P.borderStrong)

/**
 * 文件树的一行。名字太长时只占一行、中间用「…」省略；
 * 点被省略了的文件名 → 展开显示完整的名字（再点收起），勾选用左边的勾选框；名字没被省略时点一下就是勾选。
 * 文件夹点一下是展开 / 收起，展开的文件夹显示完整的名字（它就是下面这些文件的标题）。
 */
@Composable
private fun PanTreeRow(s: PanShare, n: PanNode, vm: MainViewModel) {
    val pan = vm.pan
    val open = n.nameOpen || (n.isDir && n.expanded)
    val pad = rowPad(20.sp)
    Row(Modifier.fillMaxWidth().clickable {
            when {
                n.isDir -> pan.expand(s, n)
                n.nameCut || n.nameOpen -> n.nameOpen = !n.nameOpen
                else -> pan.toggle(n)
            }
        }.padding(start = (2 + n.depth * 14).dp, end = 10.dp), verticalAlignment = Alignment.Top) {
        // 缩进、箭头、勾选框都比以前窄一点，把地方让给名字（深一层的文件以前只剩六七个字的位置）
        Box(Modifier.width(22.dp).height(ROW_H), contentAlignment = Alignment.Center) {
            if (n.isDir) LIcon(if (n.expanded) LineIcons.ChevronDown else LineIcons.ChevronRight, P.text3, 16.dp)
        }
        TriStateCheckbox(n.state, { pan.toggle(n) }, colors = checkColors(), modifier = Modifier.width(34.dp).height(ROW_H))
        Box(Modifier.height(ROW_H), contentAlignment = Alignment.Center) { LIcon(fileIcon(n.name, n.isDir), P.text3, 18.dp) }
        Spacer(Modifier.width(6.dp))
        val info = when {         // 右边那一列：文件大小 / 文件夹的读取进度
            n.loading -> n.loadNote.ifEmpty { "读取中…" }
            n.loadNote.isNotEmpty() -> n.loadNote
            n.isDir && n.loaded && n.children.isEmpty() -> "空文件夹"
            n.isDir -> ""
            else -> fmtSize(n.size)
        }
        // 展开了全名的文件：名字占满整行（右边那一列让出来），大小挪到名字下面，免得只差一两个字也折成两行
        val below = open && !n.isDir
        Column(Modifier.weight(1f).padding(vertical = pad).animateContentSize()) {
            NameText(n.name, open, { n.nameCut = it }, middle = !n.isDir)
            if (below && info.isNotEmpty()) Text(info, fontSize = 12.sp, lineHeight = 18.sp, color = P.text3)
        }
        if (!below) {
            Spacer(Modifier.width(6.dp))
            Text(info, fontSize = 12.sp, lineHeight = 20.sp, color = P.text3, maxLines = 1, modifier = Modifier.padding(vertical = pad))
        }
    }
}

// ================================================================ 下载进度

@Composable
private fun batchStatus(b: PanBatch, st: BatchStats): Pair<String, Color> = when {
    b.removal.waiting -> "正在移除" to P.text3
    st.listFailed -> "任务列表读取失败" to P.err
    b.removal.failed && st.total == 0 -> "未确认移除，请重试" to P.err
    st.waitingForList(b.taskIds.size, PanEngine.alive, PanEngine.tasksLoaded) -> "等待中" to P.text3
    st.total == 0 -> "任务已删除" to P.text3
    st.active > 0 -> ("${(st.progress * 100).toInt()}%" + if (st.phase.isNotEmpty() && !longPhase(st)) " · ${st.phase}" else "") to P.brand
    st.failed > 0 -> (if (st.total > 1) "${st.failed} 个文件失败" else "下载失败") to P.err
    st.paused > 0 && st.heldByNet > 0 -> "已暂停 · 等连上 Wi-Fi" to P.warn
    st.paused > 0 -> "已暂停" to P.text3
    else -> (if (st.verified == st.total) "已完成 · ✓ 校验通过" else "已完成") to P.ok
}

/** 长的状态（种子下不动的原因）不和百分比挤在一行，放到下面单独显示（见 BatchReason） */
private fun longPhase(st: BatchStats) = st.phase.length > 18

private fun batchDetail(st: BatchStats) = listOfNotNull(
    if (st.total > 1) "${st.done}/${st.total} 个文件" else null,      // 一个任务（单个文件 / 一个种子）时不说「0/1 个文件」
    if (st.size > 0 && (st.active > 0 || st.paused > 0)) "${fmtSize(st.downloaded).ifEmpty { "0 MB" }} / ${fmtSize(st.size)}"
    else if (st.size > 0) fmtSize(st.size) else null,
    if (st.speed > 0) "${fmtSize(st.speed)}/s" else null,
).joinToString(" · ")

@Composable
private fun batchColor(st: BatchStats) = when {
    st.active > 0 -> P.brand
    st.failed > 0 -> P.err
    st.paused > 0 -> P.text4
    else -> P.ok
}

/** 网盘卡片里的一行下载进度 */
@OptIn(ExperimentalLayoutApi::class)
@Composable
fun PanBatchLine(b: PanBatch, vm: MainViewModel) {
    val ctx = LocalContext.current
    val st = vm.pan.stats(b)
    Column(Modifier.padding(top = 10.dp)) {
        Box(Modifier.fillMaxWidth().height(1.dp).background(P.border))
        Spacer(Modifier.height(8.dp))
        Row(verticalAlignment = Alignment.CenterVertically) {
            val (status, color) = batchStatus(b, st)
            // 一行放得下就一行；放不下时（字体大、状态文字长）大小和速度换到下一行，状态文字完整显示
            FlowRow(Modifier.weight(1f), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Text(status, fontSize = 13.sp, lineHeight = 18.sp, color = color)
                Text(batchDetail(st), fontSize = 12.sp, lineHeight = 18.sp, color = P.text3)
            }
            Spacer(Modifier.width(6.dp))
            BatchPrimaryButton(b, st, vm, ctx)
        }
        Spacer(Modifier.height(4.dp))
        ProgressLine(st.progress, batchColor(st))
        BatchReason(b, st, vm)
    }
}

/** 失败的原因、下不动的原因，完整显示（比如要腾出多少空间，写在最后面）。没登录、登录失效的：下面直接放登录按钮，登录好了自动接着下 */
@Composable
private fun BatchReason(b: PanBatch, st: BatchStats, vm: MainViewModel) {
    val text = if (st.active > 0) (if (longPhase(st)) st.phase else "") else if (st.failed > 0) st.error else ""
    if (text.isNotEmpty()) Text(text, fontSize = 13.sp, lineHeight = 18.sp, color = P.text2, modifier = Modifier.padding(top = 6.dp))
    b.tasks().firstOrNull { it.notice.isNotBlank() }?.let {
        Text(it.notice, fontSize = 13.sp, lineHeight = 18.sp, color = P.text2, modifier = Modifier.padding(top = 6.dp))
    }
    if (st.active == 0 && st.needLogin) Row(Modifier.fillMaxWidth().padding(top = 8.dp), horizontalArrangement = Arrangement.End) {
        PrimaryButton("登录 ${b.name}", icon = LineIcons.User) { vm.pan.startLogin(b.provider) }
    }
}

@Composable
private fun BatchPrimaryButton(b: PanBatch, st: BatchStats, vm: MainViewModel, ctx: Context) {
    when {
        st.listFailed -> RoundIcon(LineIcons.Refresh, { PanEngine.retryIfNeeded() }, size = 32.dp, iconSize = 17.dp)
        st.active > 0 -> RoundIcon(LineIcons.Pause, { vm.pan.pause(b) }, size = 32.dp, iconSize = 17.dp)
        st.failed > 0 -> RoundIcon(LineIcons.Refresh, { vm.pan.resume(b) }, size = 32.dp, iconSize = 17.dp)
        st.paused > 0 -> RoundIcon(LineIcons.Play, { vm.pan.resume(b) }, size = 32.dp, iconSize = 17.dp)
        st.total > 0 -> RoundIcon(LineIcons.PlayCircle, { openBatch(b, ctx, vm) }, size = 32.dp, iconSize = 19.dp, tint = P.ok)
    }
}

private fun openBatch(b: PanBatch, ctx: Context, vm: MainViewModel) {
    val done = b.tasks().filter { it.status == TaskStatus.COMPLETED && it.filePath.isNotEmpty() }
    // BT 种子下下来常常是一个文件夹：打开系统的「下载」
    if (done.size == 1 && File(done[0].filePath).isFile) openPanFile(ctx, done[0].filePath, vm) else openDownloads(ctx, vm)
}

/** 下载页里的一批网盘文件 */
@Composable
fun PanBatchCard(b: PanBatch, vm: MainViewModel) {
    val ctx = LocalContext.current
    val st = vm.pan.stats(b)
    var showFiles by rememberSaveable(b.id) { mutableStateOf(false) }
    var page by rememberSaveable(b.id) { mutableIntStateOf(0) }
    val filesState = key(b.id, page) { rememberLazyListState() }
    // 移除会提交整批任务，重连期间不能按零星更新的文件数量确认。
    val waiting = st.waitingForList(b.taskIds.size, PanEngine.alive, PanEngine.tasksLoaded)
    var confirm by remember(b.id, waiting) { mutableStateOf(false) }
    CardBox(padding = 12.dp) {
        Row {
            ProviderTile(b.provider, 96.dp, 54.dp)
            Spacer(Modifier.width(12.dp))
            Column(Modifier.weight(1f)) {
                FoldTitle(b.title, 2, 14.sp, 19.sp, P.text, FontWeight.SemiBold)
                Spacer(Modifier.height(4.dp))
                TagLine(b.name) { "${st.files} 个文件" + if (st.size > 0) " · ${fmtSize(st.size)}" else "" }
            }
        }
        Spacer(Modifier.height(10.dp))
        ProgressLine(st.progress, batchColor(st), height = 6.dp)
        val (status, color) = batchStatus(b, st)
        Row(Modifier.padding(top = 6.dp), verticalAlignment = Alignment.CenterVertically) {
            Column(Modifier.weight(1f)) {
                Text(status, color = color, fontSize = 13.sp, lineHeight = 18.sp)
                val detail = if (st.active == 0 && st.failed == 0 && st.paused == 0 && st.total > 0)
                    "已保存到「下载/${b.saveDir.substringAfter("/Download/")}」" else batchDetail(st)
                if (detail.isNotEmpty()) Text(detail, color = P.text3, fontSize = 12.sp, maxLines = 4, overflow = TextOverflow.Ellipsis)   // 大字体下存的位置要三行
                val cloud = vm.cloud.status("batch:${b.id}")
                    ?: if (vm.cloud.isFlagged(b.id) && st.active > 0) "下完后上传云盘" to P.text3 else null
                cloud?.let { (t, col) -> Text(t, color = col, fontSize = 12.sp) }
                // 「传到云盘」放在状态下面（和「移除」「打开」挤在一行时，状态文字会被挤成很窄的一条）
                val cloudAction = when {
                    vm.cloud.groups["batch:${b.id}"]?.state == TaskStatus.FAILED -> Triple<String, Color, () -> Unit>("重传云盘", P.err, { vm.cloud.retry("batch:${b.id}") })
                    vm.cloud.loggedIn && st.total > 0 && st.active == 0 && st.done > 0 && vm.cloud.groups["batch:${b.id}"] == null ->
                        Triple<String, Color, () -> Unit>("传到云盘", P.accent, { vm.cloud.uploadBatch(b) })
                    else -> null
                }
                cloudAction?.let { (t, col, go) ->
                    Text(t, color = col, fontSize = 13.sp, modifier = Modifier.padding(top = 2.dp).clip(RoundedCornerShape(6.dp))
                        .clickable(onClick = go).padding(vertical = 4.dp))
                }
            }
            TextButton(onClick = { confirm = true }, enabled = !waiting) {
                Text(if (st.active > 0) "删除" else "移除", color = if (waiting) P.text4 else P.text3)
            }
            when {
                st.listFailed -> OutlineButton("重试", icon = LineIcons.Refresh) { PanEngine.retryIfNeeded() }
                st.active > 0 -> OutlineButton("暂停") { vm.pan.pause(b) }
                st.failed > 0 -> OutlineButton("重试", icon = LineIcons.Refresh) { vm.pan.resume(b) }
                st.paused > 0 -> OutlineButton("继续", icon = LineIcons.Play) { vm.pan.resume(b) }
                st.total > 0 -> PrimaryButton("打开", icon = LineIcons.PlayCircle) { openBatch(b, ctx, vm) }
            }
        }
        BatchReason(b, st, vm)
        val many = st.total > 1
        if (many) Row(Modifier.fillMaxWidth().clip(RoundedCornerShape(8.dp)).clickable { showFiles = !showFiles }
            .padding(vertical = 6.dp), verticalAlignment = Alignment.CenterVertically) {
            Text(if (showFiles) "收起" else "查看每个文件", fontSize = 13.sp, color = P.text2)
            LIcon(if (showFiles) LineIcons.ChevronUp else LineIcons.ChevronDown, P.text3, 15.dp)
        }
        if (showFiles && many) {
            // 按入队顺序固定行，更新进度或重试时不跳到别的文件。
            val tasks = b.tasks()
            val last = tasks.lastIndex / PAN_PAGE_SIZE
            val current = page.coerceIn(0, last)
            if (last > 0) {
                Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.Center,
                    verticalAlignment = Alignment.CenterVertically) {
                    TextButton(onClick = { page = 0 }, enabled = current > 0) { Text("首页", fontSize = 12.sp) }
                    RoundIcon(LineIcons.ChevronLeft, { page = current - 1 }, enabled = current > 0)
                    Text("${current + 1} / ${last + 1}", fontSize = 12.sp, color = P.text2,
                        modifier = Modifier.widthIn(max = 82.dp), maxLines = 1)
                    RoundIcon(LineIcons.ChevronRight, { page = current + 1 }, enabled = current < last)
                    TextButton(onClick = { page = last }, enabled = current < last) { Text("末页", fontSize = 12.sp) }
                }
            }
            LazyColumn(Modifier.fillMaxWidth().heightIn(max = 350.dp), state = filesState) {
                items(panFilePage(tasks, current), key = { it.id }) { PanFileRow(it, vm, ctx) }
            }
        }
    }
    if (confirm) {
        AlertDialog(onDismissRequest = { confirm = false }, containerColor = P.surface, shape = RoundedCornerShape(22.dp),
            title = { Text(if (st.active > 0 || st.total > st.done) "删除这些下载任务？" else "从列表移除？", color = P.text, fontSize = 18.sp) },
            text = { Text("「${b.title}」共 ${st.files} 个文件。可以只删任务、保留已经下载的文件，也可以连文件一起删除。",
                color = P.text2, fontSize = 14.sp, lineHeight = 21.sp) },
            confirmButton = {
                Column(horizontalAlignment = Alignment.End) {
                    TextButton(onClick = { confirm = false; vm.pan.delete(b, false) }) { Text("删除任务，保留文件", color = P.accent) }
                    TextButton(onClick = { confirm = false; vm.pan.delete(b, true) }) { Text("连同文件一起删除", color = P.err) }
                    TextButton(onClick = { confirm = false }) { Text("取消", color = P.text2) }
                }
            })
    }
}

@Composable
private fun PanFileRow(t: PanTask, vm: MainViewModel, ctx: Context) {
    var open by remember { mutableStateOf(false) }
    var cut by remember { mutableStateOf(false) }
    // 名字被省略了：点名字展开成完整的，再点收起
    Row(Modifier.fillMaxWidth().clip(RoundedCornerShape(8.dp)).clickable(enabled = cut || open) { open = !open }
        .padding(vertical = 4.dp), verticalAlignment = Alignment.CenterVertically) {
        LIcon(fileIcon(t.name), P.text3, 16.dp)
        Spacer(Modifier.width(8.dp))
        NameText(t.name, open, { cut = it }, Modifier.weight(1f).animateContentSize(), fontSize = 13.sp, lineHeight = 18.sp,
            color = P.text2)
        Spacer(Modifier.width(6.dp))
        val (text, color) = when (t.status) {
            TaskStatus.COMPLETED -> "完成" to P.ok
            TaskStatus.FAILED -> "失败" to P.err
            TaskStatus.RUNNING -> (if (t.size > 0) "${(t.downloaded * 100 / t.size)}%" else "下载中") to P.brand
            TaskStatus.PAUSED -> "已暂停" to P.text3
            else -> "等待中" to P.text3
        }
        Text(text, fontSize = 12.sp, color = color)
        when (t.status) {
            TaskStatus.FAILED -> RoundIcon(LineIcons.Refresh, { vm.pan.retryTask(t) }, size = 30.dp, iconSize = 15.dp)
            TaskStatus.COMPLETED -> RoundIcon(LineIcons.PlayCircle, { openPanFile(ctx, t.filePath, vm) }, size = 30.dp, iconSize = 16.dp)
        }
    }
    if (t.notice.isNotEmpty()) Text(t.notice, fontSize = 12.sp, lineHeight = 16.sp, color = P.text2,
        modifier = Modifier.padding(start = 24.dp))
    if (t.status == TaskStatus.FAILED && t.error.isNotEmpty()) Text(t.error, fontSize = 12.sp, lineHeight = 16.sp, color = P.err,
        modifier = Modifier.padding(start = 24.dp))
}

// ================================================================ 扫码登录 / 凭证 / 验证码

private fun saveQr(ctx: Context, png: ByteArray, name: String): Boolean = runCatching {
    val values = ContentValues().apply {
        put(MediaStore.MediaColumns.DISPLAY_NAME, "$name-登录二维码-${System.currentTimeMillis() / 1000}.png")
        put(MediaStore.MediaColumns.MIME_TYPE, "image/png")
        put(MediaStore.MediaColumns.RELATIVE_PATH, "${Environment.DIRECTORY_PICTURES}/${Storage.FOLDER}")
    }
    val uri: Uri = ctx.contentResolver.insert(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, values) ?: return false
    ctx.contentResolver.openOutputStream(uri)!!.use { it.write(png) }
    true
}.getOrDefault(false)

/** 登录失效了、又不想再登这个号：在登录窗口里就能退出（设置里那一行点了是重新登录） */
@Composable
private fun ForgetAccount(l: PanLogin, vm: MainViewModel) {
    if (vm.pan.accounts.any { it.provider == l.provider && it.loggedIn && it.expired })
        TextButton(onClick = { vm.pan.login = null; vm.pan.logout(l.provider) }) { Text("不再登录这个账号，退出", color = P.text2, fontSize = 13.sp) }
}

@Composable
fun PanLoginDialog(l: PanLogin, vm: MainViewModel) {
    val ctx = LocalContext.current
    var token by remember(l) { mutableStateOf<String?>(null) }
    LaunchedEffect(l) {
        while (true) {
            delay(2000)
            vm.pan.pollQr(l)
        }
    }
    if (l.web) {
        PanBrowserLogin(l, vm)
        return
    }
    AlertDialog(onDismissRequest = { vm.pan.login = null }, containerColor = P.surface, shape = RoundedCornerShape(22.dp),
        title = { Text(l.title, color = P.text, fontSize = 18.sp) },
        text = {
            Column(Modifier.verticalScroll(rememberScrollState()), horizontalAlignment = Alignment.CenterHorizontally) {
                Box(Modifier.size(220.dp).clip(RoundedCornerShape(14.dp)).background(Color.White), contentAlignment = Alignment.Center) {
                    val img = l.image
                    if (img != null) Image(img, "登录二维码", Modifier.size(200.dp), contentScale = ContentScale.Fit,
                        filterQuality = FilterQuality.None)
                    else Spark(34.dp, busy = true)
                }
                Spacer(Modifier.height(10.dp))
                Text(l.status, fontSize = 14.sp, color = if (l.expired) P.err else P.text2)
                Spacer(Modifier.height(8.dp))
                Text((l.hint.ifEmpty { "请用${l.name} App 扫码" }) + "。\n手机扫不了自己的屏幕：先点「保存二维码」（或截屏），" +
                    "再在${l.name} App 的「扫一扫」里选相册中的这张图片，然后回到这里。",
                    fontSize = 13.sp, color = P.text3, lineHeight = 19.sp)
                Spacer(Modifier.height(6.dp))
                Text("登录信息加密保存在本机 App 里，只用于下载网盘分享。", fontSize = 12.sp, color = P.text4)
                TextButton(onClick = { token = "" }) { Text("粘贴凭证登录（备用）", color = P.text2, fontSize = 13.sp) }
                ForgetAccount(l, vm)
            }
        },
        confirmButton = {
            if (l.expired) TextButton(onClick = { vm.pan.requestQr(l) }) { Text("刷新二维码", color = P.accent) }
            else TextButton(enabled = l.png != null, onClick = {
                val ok = l.png?.let { saveQr(ctx, it, l.name) } ?: false
                vm.toast(if (ok) "✓ 已保存到相册「图片/${Storage.FOLDER}」，去${l.name} App 扫一扫里选这张图" else "保存失败，可以直接截屏")
            }) { Text("保存二维码", color = P.accent) }
        },
        dismissButton = { TextButton(onClick = { vm.pan.login = null }) { Text("取消", color = P.text2) } })
    token?.let { t ->
        var value by remember { mutableStateOf(t) }
        val help = mapOf(
            "pan123" to "在电脑浏览器里登录 123云盘网页版，F12 → 应用 → 本地存储 → 复制 authorToken 的值。",
            "baidu" to "在电脑浏览器里登录百度网盘网页版，F12 → 应用 → Cookie → 复制 BDUSS 和 STOKEN，按「BDUSS=…; STOKEN=…」粘贴。",
            "quark" to "在电脑浏览器里登录夸克网盘网页版，F12 → 网络 → 任意 drive-pc.quark.cn 请求 → 复制请求头里整段 Cookie。")
        AlertDialog(onDismissRequest = { token = null }, containerColor = P.surface, shape = RoundedCornerShape(22.dp),
            title = { Text("粘贴${l.name}登录凭证", color = P.text, fontSize = 18.sp) },
            text = {
                FitAboveKeyboard()
                Column(Modifier.verticalScroll(rememberScrollState())) {
                    Text(help[l.provider] ?: "粘贴网页版的登录凭证。", fontSize = 13.sp, color = P.text3, lineHeight = 19.sp)
                    Spacer(Modifier.height(10.dp))
                    OutlinedTextField(value, { value = it }, shape = RoundedCornerShape(12.dp), maxLines = 4)
                }
            },
            confirmButton = { TextButton(enabled = value.isNotBlank(), onClick = { token = null; vm.pan.loginToken(l.provider, value) }) {
                Text("登录", color = P.accent) } },
            dismissButton = { TextButton(onClick = { token = null }) { Text("取消", color = P.text2) } })
    }
}

/** 在浏览器里授权登录（PikPak）。点空白处不关：多半是刚从浏览器切回来，误点一下就白授权了 */
@Composable
private fun PanBrowserLogin(l: PanLogin, vm: MainViewModel) {
    AlertDialog(onDismissRequest = {}, containerColor = P.surface, shape = RoundedCornerShape(22.dp),
        title = { Text(l.title, color = P.text, fontSize = 18.sp) },
        text = {
            Column(Modifier.verticalScroll(rememberScrollState())) {
                if (l.hint.isNotEmpty()) Text(l.hint + "。授权完回到这里就行，浏览器停在打不开的页面也没关系。",
                    fontSize = 14.sp, color = P.text2, lineHeight = 21.sp, modifier = Modifier.padding(bottom = 12.dp))
                Row(verticalAlignment = Alignment.CenterVertically) {
                    if (!l.expired) { Spark(18.dp, busy = true); Spacer(Modifier.width(8.dp)) }
                    Text(l.status, fontSize = 14.sp, color = if (l.expired) P.err else P.text2, lineHeight = 20.sp)
                }
                if (l.link2.isNotEmpty() && !l.expired) TextButton(onClick = { vm.pan.openLogin(l, l.link2) }) {
                    Text("授权完这里没反应？换一种方式", color = P.text2, fontSize = 13.sp)
                }
                Spacer(Modifier.height(10.dp))
                Text("授权是在 ${l.name} 自己的网页上点的，本软件看不到你的密码。网页上会写这不是 ${l.name} 发布的应用、没有核实过：" +
                    "第三方软件都这样，不是出错。登录信息加密保存在本机 App 里，只用于下载网盘分享。",
                    fontSize = 12.sp, color = P.text3, lineHeight = 18.sp)
                ForgetAccount(l, vm)
            }
        },
        confirmButton = {
            if (l.expired) TextButton(onClick = { vm.pan.requestQr(l) }) { Text("重新开始", color = P.accent) }
            else TextButton(enabled = l.link.isNotEmpty(), onClick = { vm.pan.openLogin(l, l.link) }) {
                Text("在浏览器里登录", color = if (l.link.isNotEmpty()) P.accent else P.text4)
            }
        },
        dismissButton = { TextButton(onClick = { vm.pan.login = null }) { Text("取消", color = P.text2) } })
}

@Composable
fun PanCaptchaDialog(c: org.json.JSONObject, vm: MainViewModel) {
    var code by remember(c.optString("id")) { mutableStateOf("") }
    val img = remember(c.optString("id")) {
        runCatching {
            val bytes = android.util.Base64.decode(c.optString("image").substringAfter(","), android.util.Base64.DEFAULT)
            android.graphics.BitmapFactory.decodeByteArray(bytes, 0, bytes.size)?.asImageBitmap()
        }.getOrNull()
    }
    val name = PAN_PROVIDERS[c.optString("provider")] ?: "网盘"
    val busy = vm.pan.captchaBusy
    LaunchedEffect(busy) { if (busy) { delay(20_000); vm.pan.answerCaptcha(null) } }      // 换不出来（断网了）：别一直转圈
    AlertDialog(onDismissRequest = {}, containerColor = P.surface, shape = RoundedCornerShape(22.dp),
        title = { Text("${name}需要输入验证码", color = P.text, fontSize = 18.sp) },
        text = {
            FitAboveKeyboard()
            Column(Modifier.verticalScroll(rememberScrollState()), horizontalAlignment = Alignment.CenterHorizontally) {
                if (c.optString("prompt").isNotEmpty()) Text(c.optString("prompt"), fontSize = 13.sp, color = P.text3)
                // 百度给的图很小（一百来个像素宽）：铺满窗口的宽度放大显示，点一下换一张
                Box(Modifier.padding(top = 12.dp).fillMaxWidth().height(108.dp).clip(RoundedCornerShape(12.dp)).background(Color.White)
                    .border(1.dp, P.border, RoundedCornerShape(12.dp)).clickable(enabled = !busy) { vm.pan.refreshCaptcha() },
                    contentAlignment = Alignment.Center) {
                    if (busy) CircularProgressIndicator(Modifier.size(24.dp), color = P.accent, strokeWidth = 2.dp)
                    else if (img != null) Image(img, "验证码图片", Modifier.fillMaxSize().padding(8.dp), contentScale = ContentScale.Fit,
                        filterQuality = FilterQuality.High)
                }
                TextButton(enabled = !busy, onClick = { vm.pan.refreshCaptcha() }) { Text("看不清，换一张", fontSize = 13.sp, color = P.accent) }
                OutlinedTextField(code, { code = it.take(32) }, Modifier.fillMaxWidth(), singleLine = true, shape = RoundedCornerShape(12.dp),
                    placeholder = { Text("图片里的字符") }, textStyle = LocalTextStyle.current.copy(fontSize = 19.sp, letterSpacing = 2.sp),
                    keyboardOptions = KeyboardOptions(autoCorrectEnabled = false, imeAction = ImeAction.Done),
                    keyboardActions = KeyboardActions(onDone = { if (code.isNotBlank() && !busy) vm.pan.answerCaptcha(code) }))
            }
        },
        confirmButton = { TextButton(enabled = code.isNotBlank() && !busy, onClick = { vm.pan.answerCaptcha(code) }) { Text("提交", color = P.accent) } },
        dismissButton = { TextButton(onClick = { vm.pan.answerCaptcha(null) }) { Text("取消", color = P.text2) } })
}

// ================================================================ 设置：网盘账号 / 网盘下载

@Composable
fun PanAccountRows(vm: MainViewModel) {
    var confirmLogout by remember { mutableStateOf<String?>(null) }
    PAN_LOGIN_PROVIDERS.forEach { p ->
        val a = vm.pan.accounts.firstOrNull { it.provider == p }
        val name = PAN_PROVIDERS[p] ?: p
        val web = p in PAN_BROWSER_LOGIN
        val gone = a?.loggedIn == true && a.expired         // 登录已经失效：点一下就重新登录
        val ok = a?.loggedIn == true && !gone
        val who = if (a == null) "" else listOf(a.nickname, a.vip).filter { it.isNotEmpty() }.joinToString(" · ")
        SettingsRow(LineIcons.named(PAN_LOGOS[p] ?: "folder"), name, when {
            !PanEngine.alive -> PanEngine.error.ifEmpty { "网盘解析组件正在启动…" }
            a == null || !a.loggedIn -> a?.note ?: "扫码登录后才能下载"
            gone -> "登录已经失效" + (if (a.nickname.isNotEmpty()) "（${a.nickname}）" else "") + "，要重新登录"
            else -> (if (a.checked && !a.offline) "登录有效" else "已登录") + (if (who.isNotEmpty()) "：$who" else "") +
                    (if (a.offline) " · 没连上${if (web) " " else ""}$name，不知道登录还有没有效" else "")
        }, subtitleColor = if (gone) P.err else if (ok) P.ok else null,
            onClick = { if (ok) confirmLogout = p else vm.pan.startLogin(p) }) {
            Text(if (ok) "退出" else if (gone) (if (web) "重新登录" else "重新扫码") else if (web) "登录" else "扫码登录",
                color = if (ok) P.text3 else P.accent, fontSize = 14.sp)
        }
    }
    if (PanEngine.alive && vm.pan.accounts.any { it.loggedIn && it.provider in PAN_LOGIN_PROVIDERS }) {
        val busy = vm.pan.checkingAccounts
        SettingsRow(LineIcons.Refresh, if (busy) "正在检查网盘登录…" else "重新检查网盘登录",
            onClick = if (busy) null else vm.pan::recheckAccounts)
    }
    SettingsRow(LineIcons.named("brand_mega"), "Mega", "分享链接不需要登录就能下载（国内要开 VPN）", divider = false)
    confirmLogout?.let { p ->
        val web = p in PAN_BROWSER_LOGIN
        val name = (PAN_PROVIDERS[p] ?: p).let { if (web) " $it " else it }
        AlertDialog(onDismissRequest = { confirmLogout = null }, containerColor = P.surface, shape = RoundedCornerShape(22.dp),
            title = { Text("退出${name}？".replace(" ？", "？"), color = P.text, fontSize = 18.sp) },
            text = { Text(if (web) "本机保存的登录信息会被删除。想把给本软件的授权也收回，到${name}网页版的「账号与安全 → 已连接的应用」里移除。"
                else "本机保存的登录信息会被删除，下次下载${name}的分享要重新扫码。", color = P.text2, fontSize = 14.sp, lineHeight = 21.sp) },
            confirmButton = { TextButton(onClick = { confirmLogout = null; vm.pan.logout(p) }) { Text("退出", color = P.err) } },
            dismissButton = { TextButton(onClick = { confirmLogout = null }) { Text("取消", color = P.text2) } })
    }
}

@Composable
private fun Stepper(value: Int, range: IntRange, onChange: (Int) -> Unit) {
    Row(Modifier.clip(RoundedCornerShape(12.dp)).border(1.dp, P.borderStrong, RoundedCornerShape(12.dp)),
        verticalAlignment = Alignment.CenterVertically) {
        RoundIcon(LineIcons.ChevronLeft, { if (value > range.first) onChange(value - 1) },
            size = 36.dp, iconSize = 16.dp, enabled = value > range.first)
        Text("$value", fontSize = 15.sp, color = P.text, modifier = Modifier.widthIn(min = 26.dp))
        RoundIcon(LineIcons.ChevronRight, { if (value < range.last) onChange(value + 1) }, size = 36.dp, iconSize = 16.dp,
            enabled = value < range.last)
    }
}

@Composable
fun PanSettingRows(vm: MainViewModel) {
    val st = PanEngine.settings
    SettingsRow(LineIcons.Download, "同时下载几个文件", "一批网盘文件里，同时下载的个数") {
        Stepper(st.optInt("maxConcurrent", 3), 1..10) { vm.pan.changeSetting("maxConcurrent", it) }
    }
    SettingsRow(LineIcons.Link, "每个文件的连接数", "越多一般越快；百度网盘非会员会自动只用 1 条，防止被限速") {
        Stepper(st.optInt("connsPerTask", 8), 1..16) { vm.pan.changeSetting("connsPerTask", it) }
    }
    var open by remember { mutableStateOf(false) }
    val limits = listOf(0, 1024, 2048, 5120, 10240, 20480)
    val cur = st.optInt("speedLimitKB", 0)
    SettingsRow(LineIcons.Clock, "限速", "网盘、种子、Telegram 下载加起来" + if (cur == 0) "的速度上限" else "不超过 ${fmtSize(cur * 1024L)}/s",
        divider = false, onClick = { open = true }) {
        Box {
            Text(if (cur == 0) "不限速" else "${fmtSize(cur * 1024L)}/s", color = P.text2, fontSize = 14.sp)
            DropdownMenu(open, { open = false }, containerColor = P.surface, shape = RoundedCornerShape(14.dp)) {
                limits.forEach { kb ->
                    DropdownMenuItem(text = { Text(if (kb == 0) "不限速" else "${fmtSize(kb * 1024L)}/s", color = P.text) },
                        onClick = { open = false; vm.pan.changeSetting("speedLimitKB", kb) })
                }
            }
        }
    }
}
