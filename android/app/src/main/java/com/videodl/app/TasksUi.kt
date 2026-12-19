package com.videodl.app

import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import coil3.compose.AsyncImage

// ================================================================ 下载进度

@Composable
private fun taskStatus(task: DownloadTask): Pair<String, Color> =
    if (task.cancelling && task.active) "正在取消…" to P.text3
    else if (task.pausing && task.active) "正在暂停…" to P.text3 else when (task.status) {
    TaskStatus.QUEUED -> "等待中" to P.text3
    TaskStatus.RUNNING -> ("${(task.progress * 100).toInt()}%" + if (task.stage.isNotEmpty()) " · ${task.stage}" else "") to P.brand
    TaskStatus.MERGING -> ("合并音视频" + postText(task.postProgress, task.postLeft).ifEmpty { "…" }) to P.info
    TaskStatus.CONVERTING -> ((if (task.stage in listOf("转成 GIF", "提取音轨")) task.stage else "转换为 MP4") +
        postText(task.postProgress, task.postLeft).ifEmpty { "…" }) to P.info
    TaskStatus.BURNING -> ("生成弹幕版 ${(task.progress * 100).toInt()}%" + if (task.stage.isNotEmpty()) " · ${task.stage}" else "") to P.accent
    TaskStatus.SAVING -> "保存到下载文件夹…" to P.info
    TaskStatus.FINISHING -> (if (task.canSkipExtras) "主文件已保存，正在处理附件…" else "正在收尾…") to P.info
    TaskStatus.DONE -> "已完成" to P.ok
    TaskStatus.CANCELLED -> "已取消" to P.text3
    TaskStatus.PAUSED -> when {
        task.waitingForNetwork -> "等待确认网络 · 可点继续重试"
        task.heldByNet -> "已暂停 · 等连上 Wi-Fi"
        else -> "已暂停"
    } to P.warn
    else -> "下载失败" to P.err
}

/** 失败原因、下完以后的说明（如「服务器上缺了 2 小段视频」）：单独占一整行、完整显示，截断了用户就不知道该怎么办 */
@Composable
private fun TaskMessage(task: DownloadTask) {
    val text = when (task.status) { TaskStatus.DONE, TaskStatus.PAUSED -> task.note; TaskStatus.FAILED -> task.error; else -> "" }
    if (text.isNotEmpty()) Text(text, fontSize = 13.sp, lineHeight = 18.sp, color = if (task.status == TaskStatus.DONE) P.warn else P.text2,
        maxLines = 12, overflow = TextOverflow.Ellipsis, modifier = Modifier.padding(top = 6.dp))
    if (task.subHint && task.status == TaskStatus.DONE) Column(Modifier.padding(top = 6.dp)) {
        Text("字幕存在「${Storage.describeExtra(LocalContext.current, Storage.SUBS_FOLDER)}」文件夹，名字和视频一样（.srt）。用 MX Player、VLC 打开视频，在播放器的字幕菜单里选这个文件就能显示。" +
            "手机自带的播放器大多不能显示字幕。", fontSize = 13.sp, lineHeight = 19.sp, color = P.text2)
        Text("知道了，不再提示", fontSize = 13.sp, color = P.accent, modifier = Modifier.padding(top = 4.dp)
            .clip(RoundedCornerShape(6.dp)).clickable { task.subHint = false }.padding(vertical = 4.dp))
    }
}

@Composable
private fun taskBarColor(task: DownloadTask) = when (task.status) {
    TaskStatus.DONE -> P.ok
    TaskStatus.FAILED -> P.err
    TaskStatus.CANCELLED -> P.text4
    TaskStatus.PAUSED -> P.warn
    TaskStatus.BURNING -> P.accent
    TaskStatus.MERGING, TaskStatus.CONVERTING, TaskStatus.SAVING, TaskStatus.FINISHING -> P.info
    else -> P.brand
}

private fun taskDetail(task: DownloadTask) = listOfNotNull(
    task.pick?.let { "${it.size}/${task.imageCount} 张" },          // 图文只下了其中几张
    if (task.status == TaskStatus.RUNNING || task.status == TaskStatus.PAUSED) when {
        task.total > 0 -> "${fmtSize(task.done).ifEmpty { "0 MB" }} / ${fmtSize(task.total)}"
        task.done > 0 -> "已下 ${fmtSize(task.done)}"            // 还不知道一共多大（只下一段时，正在定位）
        else -> null
    } else if (task.total > 0 && task.status == TaskStatus.DONE) fmtSize(task.total)
    else if (task.total > 0 && task.burn && task.status in setOf(TaskStatus.MERGING, TaskStatus.BURNING)) "原视频 ${fmtSize(task.total)}" else null,
    if (task.status == TaskStatus.RUNNING && task.speed > 0) "${fmtSize(task.speed)}/s" else null,
    // 有用户奇怪：下载时显示的和最后的文件不一样大
    if (task.total > 0 && task.burn && task.status in setOf(TaskStatus.RUNNING, TaskStatus.PAUSED, TaskStatus.MERGING, TaskStatus.BURNING)) "弹幕版通常比这大" else null,
).joinToString(" · ")

/** 嵌在视频卡片里的一行进度 */
@OptIn(ExperimentalLayoutApi::class)
@Composable
internal fun TaskLine(task: DownloadTask, vm: MainViewModel) {
    val ctx = LocalContext.current
    Column(Modifier.padding(top = 10.dp)) {
        Box(Modifier.fillMaxWidth().height(1.dp).background(P.border))
        Spacer(Modifier.height(8.dp))
        Row(verticalAlignment = Alignment.CenterVertically) {
            val (status, color) = taskStatus(task)
            // 一行放得下就一行；放不下时（字体大、状态文字长）大小和速度换到下一行，都完整显示
            FlowRow(Modifier.weight(1f), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Text(task.tag + if (task.burn) " 弹幕版" else "", fontSize = 13.sp, lineHeight = 18.sp, color = P.text2)
                Text(status, fontSize = 13.sp, lineHeight = 18.sp, color = color)
                val detail = taskDetail(task)
                if (detail.isNotEmpty()) Text(detail, fontSize = 12.sp, lineHeight = 18.sp, color = P.text3)
            }
            Spacer(Modifier.width(6.dp))
            if (task.pausable) RoundIcon(LineIcons.Pause, { vm.pauseTask(task) }, size = 32.dp, iconSize = 17.dp)
            when {
                task.status == TaskStatus.PAUSED -> ResumeVideo(task, vm, compact = true)
                task.canSkipExtras -> TextButton(onClick = { vm.cancel(task) }) { Text("跳过附件", color = P.text3) }
                task.cancellable -> RoundIcon(LineIcons.X, { vm.cancel(task) }, size = 32.dp, iconSize = 17.dp)
                task.active -> Spacer(Modifier.size(32.dp))
                task.status == TaskStatus.DONE -> RoundIcon(LineIcons.PlayCircle, { task.savedUri?.let { openUri(ctx, it, task.mime, vm) } },
                    size = 32.dp, iconSize = 19.dp, tint = P.ok)
                else -> RoundIcon(LineIcons.Refresh, { vm.retry(task) }, size = 32.dp, iconSize = 17.dp)
            }
        }
        Spacer(Modifier.height(4.dp))
        ProgressLine(if (task.status == TaskStatus.DONE) 1f else if (task.postProgress > 0f) task.postProgress else task.progress, taskBarColor(task),
            indeterminate = task.postProgress <= 0f &&
                task.status in setOf(TaskStatus.MERGING, TaskStatus.CONVERTING, TaskStatus.SAVING, TaskStatus.FINISHING))
        TaskMessage(task)
    }
}

// ================================================================ 下载页

@Composable
internal fun TasksScreen(vm: MainViewModel, back: () -> Unit) {
    Column(Modifier.fillMaxSize().statusBarsPadding().navigationBarsPadding()) {
        TopBar("下载", back) {
            if (vm.tasks.any { it.clearable } || vm.pan.batches.any { it.state == TaskStatus.DONE }) TextButton(onClick = {
                vm.tasks.filter { it.clearable }.forEach { vm.removeTask(it) }
                vm.pan.clearFinished()
            }) {
                Text("清除已结束", color = P.text2)
            }
        }
        LazyColumn(Modifier.fillMaxSize(), contentPadding = PaddingValues(14.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
            if (vm.tasks.isEmpty() && vm.pan.batches.isEmpty()) item {
                EmptyState("还没有下载任务", "在首页粘贴视频、网盘、磁力或 Telegram 链接，点「下载」；下载在后台进行，通知栏显示进度")
            }
            items(vm.pan.batches.reversed(), key = { "b${it.id}" }) { PanBatchCard(it, vm) }
            val pause = vm.tasks.any { it.pausable }
            val resume = vm.tasks.any { it.canResume }
            if (pause || resume) item(key = "videoActions") {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Text("视频任务", Modifier.weight(1f), color = P.text2, fontSize = 14.sp)
                    if (pause) TextButton(onClick = { vm.pauseVideos() }) { Text("全部暂停", color = P.brand) }
                    if (resume) TextButton(onClick = { vm.resumeVideos() }) { Text("全部继续", color = P.brand) }
                }
            }
            items(vm.tasks.reversed(), key = { "t${it.id}" }) { TaskCard(it, vm) }
        }
    }
}

@Composable
internal fun EmptyState(title: String, sub: String) {
    Column(Modifier.fillMaxWidth().padding(top = 90.dp, start = 20.dp, end = 20.dp), horizontalAlignment = Alignment.CenterHorizontally) {
        Spark(38.dp, color = P.text4)
        Spacer(Modifier.height(14.dp))
        Text(title, fontFamily = Serif, fontSize = 20.sp, color = P.text2)
        // 引导新手的副标题：关掉「显示功能说明」后不显示
        if (LocalShowTips.current) {
            Spacer(Modifier.height(8.dp))
            Text(sub, fontSize = 13.sp, color = P.text3, textAlign = TextAlign.Center, lineHeight = 19.sp)
        }
    }
}

@Composable
private fun ResumeVideo(task: DownloadTask, vm: MainViewModel, compact: Boolean = false) {
    if (task.unsupported) return
    var confirm by remember(task) { mutableStateOf(false) }
    val resume = { if (task.needsRestart) confirm = true else vm.resumeTask(task) }
    if (compact) RoundIcon(LineIcons.Play, resume, size = 32.dp, iconSize = 17.dp)
    else OutlineButton(if (task.needsRestart) "重新下载" else "继续", icon = LineIcons.Play, onClick = resume)
    if (confirm) VdAlert("从头重新下载？", "原有缓存无法安全续用，将使用新目录下载。已保存的文件会保留，建议先检查是否已经下载完成。",
        "重新下载", onConfirm = { confirm = false; vm.restartTask(task) }, onDismiss = { confirm = false })
}

@Composable
private fun TaskCard(task: DownloadTask, vm: MainViewModel) {
    val ctx = LocalContext.current
    CardBox(padding = 12.dp) {
        Row {
            Box(Modifier.size(width = 96.dp, height = 54.dp).clip(RoundedCornerShape(8.dp)).background(P.subtle)) {
                if (task.thumbnail.isNotEmpty()) AsyncImage(task.thumbnail, null, contentScale = ContentScale.Crop,
                    modifier = Modifier.fillMaxSize())
            }
            Spacer(Modifier.width(12.dp))
            Column(Modifier.weight(1f)) {
                Text(task.title, maxLines = 2, overflow = TextOverflow.Ellipsis, fontWeight = FontWeight.SemiBold, color = P.text,
                    fontSize = 14.sp, lineHeight = 19.sp)
                Spacer(Modifier.height(4.dp))
                Row(verticalAlignment = Alignment.CenterVertically) {
                    PlatformTag(task.platform)
                    val extras = listOfNotNull(if (task.burn) "弹幕版" else null,
                        if (task.subCount > 0) "+${task.subCount} 个字幕" else null, if (task.coverSaved) "+封面" else null)
                    Text("  ${task.tag}" + extras.joinToString("") { "  $it" }, color = P.text3, fontSize = 12.sp, maxLines = 1,
                        overflow = TextOverflow.Ellipsis)
                }
            }
        }
        Spacer(Modifier.height(10.dp))
        ProgressLine(if (task.status == TaskStatus.DONE) 1f else if (task.postProgress > 0f) task.postProgress else task.progress, taskBarColor(task), height = 6.dp,
            indeterminate = task.postProgress <= 0f &&
                task.status in setOf(TaskStatus.MERGING, TaskStatus.CONVERTING, TaskStatus.SAVING, TaskStatus.FINISHING))
        val (status, color) = taskStatus(task)
        Row(Modifier.padding(top = 6.dp), verticalAlignment = Alignment.CenterVertically) {
            Column(Modifier.weight(1f)) {
                // 存到哪：存的时候记下的（设置里可以改保存位置）
                val where = task.savedWhere.ifEmpty {
                    if (task.option.kind == "gallery") "相册「${Storage.FOLDER}」" else "「下载/${Storage.FOLDER}」"
                }
                Text(status + if (task.status == TaskStatus.DONE && task.savedWhere.isNotEmpty()) " · 已保存到$where" else "",
                    color = color, fontSize = 13.sp, maxLines = 4, overflow = TextOverflow.Ellipsis)
                val detail = taskDetail(task)
                if (detail.isNotEmpty() && task.status != TaskStatus.DONE) Text(detail, color = P.text3, fontSize = 12.sp)
                val cloud = vm.cloud.status(task.cloudGroup)
                    ?: if (task.cloud && task.active) "下完后上传云盘" to P.text3 else null
                cloud?.let { (t, col) -> Text(t, color = col, fontSize = 12.sp) }
                if (task.diag.isNotEmpty() && !task.active) Text("弹幕版详情", color = P.accent, fontSize = 12.sp,
                    modifier = Modifier.padding(top = 2.dp).clickable {
                        vm.diagText = (if (task.note.isNotEmpty()) task.note + "\n\n" else "") + task.diag
                    })
            }
            when {
                task.status == TaskStatus.PAUSED -> {
                    if (task.unsupported) TextButton(onClick = { vm.removeTask(task) }) { Text("移除", color = P.text3) }
                    else {
                        TextButton(onClick = { vm.cancel(task) }) { Text("取消", color = P.text3) }
                        ResumeVideo(task, vm)
                    }
                }
                task.pausable -> {
                    TextButton(onClick = { vm.cancel(task) }) { Text("取消", color = P.text3) }
                    OutlineButton("暂停", icon = LineIcons.Pause) { vm.pauseTask(task) }
                }
                task.canSkipExtras -> OutlineButton("跳过附件") { vm.cancel(task) }
                task.cancellable -> OutlineButton("取消") { vm.cancel(task) }
                task.active -> {}
                task.status == TaskStatus.DONE -> {
                    TextButton(onClick = { vm.removeTask(task) }) { Text("移除", color = P.text3) }
                    PrimaryButton("打开", icon = LineIcons.PlayCircle) { task.savedUri?.let { openUri(ctx, it, task.mime, vm) } }
                }
                else -> {
                    TextButton(onClick = { vm.removeTask(task) }) { Text("移除", color = P.text3) }
                    OutlineButton("重试", icon = LineIcons.Refresh) { vm.retry(task) }
                }
            }
        }
        TaskMessage(task)
    }
}
