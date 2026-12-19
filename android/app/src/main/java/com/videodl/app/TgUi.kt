package com.videodl.app

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.net.Uri
import androidx.compose.foundation.ExperimentalFoundationApi
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.combinedClickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.FilterQuality
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
import kotlinx.coroutines.delay
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

private val TG_PEER_KINDS = mapOf("channel" to "频道", "group" to "群组", "chat" to "群组", "bot" to "机器人", "saved" to "Saved Messages")

/** 对话的类型：「频道」「私有群组」「机器人」……没有用户名的频道、群组是私有的 */
private fun peerLabel(kind: String, username: String): String {
    val name = TG_PEER_KINDS[kind] ?: "频道"
    return if (username.isNotEmpty() || kind in TgModel.PRIVATE_KINDS) name else "私有$name"
}
private val dateFmt = SimpleDateFormat("yyyy-MM-dd", Locale.CHINA)
private val shortDateFmt = SimpleDateFormat("MM-dd", Locale.CHINA)
private val yearFmt = SimpleDateFormat("yyyy", Locale.CHINA)

/** 今年的只写月-日，省地方 */
private fun tgDate(sec: Long): String {
    if (sec <= 0) return ""
    val d = Date(sec * 1000)
    return if (yearFmt.format(d) == yearFmt.format(Date())) shortDateFmt.format(d) else dateFmt.format(d)
}

private fun tgDur(sec: Int): String {
    if (sec <= 0) return ""
    val h = sec / 3600
    val m = sec % 3600 / 60
    val s = sec % 60
    return if (h > 0) "%d:%02d:%02d".format(h, m, s) else "%d:%02d".format(m, s)
}

private fun kindIcon(kind: String, name: String) = when (kind) {
    "video", "round" -> LineIcons.Film
    "audio" -> LineIcons.Music
    "voice" -> LineIcons.Mic
    else -> when (name.substringAfterLast('.', "").lowercase()) {
        "mp4", "mkv", "avi", "mov", "webm", "ts", "flv", "m4v" -> LineIcons.Film
        "mp3", "flac", "m4a", "ogg", "wav", "opus", "aac" -> LineIcons.Music
        else -> LineIcons.FileText
    }
}

private fun copyText(ctx: Context, text: String) {
    (ctx.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager).setPrimaryClip(ClipData.newPlainText("link", text))
}

private fun openUrl(ctx: Context, url: String) = runCatching {
    ctx.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
}

/** 卡片左边的「封面」：浅灰圆角底 + 圆形的频道头像（没有时是 Telegram 的 logo，收藏夹是书签）；打开时星芒在转 */
@Composable
private fun TgTile(s: TgShare, w: Dp, h: Dp) {
    Box(Modifier.size(width = w, height = h).clip(RoundedCornerShape(10.dp)).background(P.subtle)
        .border(1.dp, P.border, RoundedCornerShape(10.dp)), contentAlignment = Alignment.Center) {
        val av = s.avatar
        when {
            s.state == "opening" -> Spark(30.dp, busy = true)
            av != null -> Image(av, null, Modifier.size(h - 16.dp).clip(CircleShape), contentScale = ContentScale.Crop)
            else -> LIcon(if (s.isSaved) LineIcons.Bookmark else LineIcons.BrandTelegram, P.text3, h * 0.42f)
        }
    }
}

@Composable
private fun TgChip(text: String, on: Boolean, onClick: () -> Unit) {
    Text(text, fontSize = 13.sp, color = if (on) P.accent else P.text2, maxLines = 1,
        modifier = Modifier.clip(CircleShape)
            .border(1.dp, if (on) P.accent.copy(alpha = 0.35f) else P.borderStrong, CircleShape)
            .background(if (on) P.accent.copy(alpha = 0.10f) else Color.Transparent)
            .clickable(onClick = onClick).padding(horizontal = 12.dp, vertical = 6.dp))
}

@Composable
private fun tgChecks() = CheckboxDefaults.colors(checkedColor = P.primary, checkmarkColor = P.onPrimary, uncheckedColor = P.borderStrong)

// ================================================================ 首页：频道卡片

@Composable
fun TgShareCard(s: TgShare, vm: MainViewModel) {
    val tg = vm.tg
    CardBox(padding = 12.dp) {
        Row {
            TgTile(s, 124.dp, 70.dp)
            Spacer(Modifier.width(12.dp))
            Column(Modifier.weight(1f)) {
                Text(s.title, fontSize = 15.sp, lineHeight = 20.sp, maxLines = 2, overflow = TextOverflow.Ellipsis,
                    color = if (s.state == "list") P.text else P.text3,
                    fontWeight = if (s.state == "list") FontWeight.SemiBold else FontWeight.Normal)
                Spacer(Modifier.height(5.dp))
                when (s.state) {
                    "opening" -> Text("正在打开…", color = P.text3, fontSize = 13.sp)
                    "login" -> Text("要先登录 Telegram 才能读取（公开频道也要）", color = P.text3, fontSize = 13.sp, lineHeight = 18.sp)
                    "error" -> Unit
                    else -> Column {
                        PlatformTag("Telegram")
                        val r = s.res
                        val kind = r?.optString("kind").orEmpty()
                        val bits = mutableListOf(peerLabel(kind, r?.optString("username").orEmpty()))
                        val members = r?.optInt("members") ?: 0
                        if (members > 0) bits.add("${TgModel.fmtCount(members)} " + if (kind == "channel") "订阅者" else "成员")
                        r?.optString("username")?.takeIf { it.isNotEmpty() }?.let { bits.add("@$it") }
                        Spacer(Modifier.height(4.dp))
                        Text(bits.joinToString(" · "), color = P.text3, fontSize = 12.sp, maxLines = 1,
                            overflow = TextOverflow.Ellipsis)
                    }
                }
            }
        }
        if (s.state == "error") ErrorNote(s.error)
        when (s.state) {
            "opening" -> Row(Modifier.fillMaxWidth().padding(top = 4.dp), horizontalArrangement = Arrangement.End) {
                TextButton(onClick = { tg.remove(s) }) { Text("移除", color = P.text3) }
            }
            "login" -> Row(Modifier.fillMaxWidth().padding(top = 8.dp), horizontalArrangement = Arrangement.End,
                verticalAlignment = Alignment.CenterVertically) {
                TextButton(onClick = { tg.remove(s) }) { Text("移除", color = P.text3) }
                PrimaryButton("登录 Telegram", icon = LineIcons.User) { tg.startLogin() }
            }
            "error" -> Row(Modifier.fillMaxWidth().padding(top = 8.dp), horizontalArrangement = Arrangement.End,
                verticalAlignment = Alignment.CenterVertically) {
                TextButton(onClick = { tg.remove(s) }) { Text("移除", color = P.text3) }
                OutlineButton("重试", icon = LineIcons.Refresh) { tg.open(s) }
            }
            "list" -> TgShareBody(s, vm)
        }
        // 这个频道的下载进度（每点一次下载一行）
        s.batchIds.mapNotNull { id -> vm.pan.batches.firstOrNull { it.id == id } }.forEach { PanBatchLine(it, vm) }
    }
}

@Composable
private fun TgShareBody(s: TgShare, vm: MainViewModel) {
    val tg = vm.tg
    RepeatBatchDialog(s.repeatBatch, s.title, { s.repeatBatch = "" }) { tg.download(s, it) }
    val counts = TG_KINDS.filter { (s.counts[it] ?: 0) > 0 }
    val r = s.res
    val about = r?.optString("about").orEmpty()
    if (about.isNotEmpty()) Text(about, fontSize = 12.sp, lineHeight = 17.sp, color = P.text3, maxLines = 2,
        overflow = TextOverflow.Ellipsis, modifier = Modifier.padding(top = 8.dp))
    r?.optString("postError")?.takeIf { it.isNotEmpty() }?.let {
        Text("链接里的那条消息：$it", fontSize = 13.sp, color = P.err, modifier = Modifier.padding(top = 8.dp))
    }
    // 机器人还没把文件发来、收藏夹是空的：告诉用户先去 Telegram 里做什么
    r?.optString("note")?.takeIf { it.isNotEmpty() }?.let {
        Text(it, fontSize = 13.sp, lineHeight = 19.sp, color = P.text2, modifier = Modifier.padding(top = 10.dp, bottom = 8.dp))
        OutlineButton("重新打开", icon = LineIcons.Refresh) { tg.open(s) }
    }
    val tabs = (if (s.list("post").isNotEmpty()) listOf("post") else emptyList()) + counts
    if (tabs.isEmpty()) {
        if (r?.optString("note").isNullOrEmpty())
            Text("这里没有视频、音频或文件", fontSize = 13.sp, color = P.text3, modifier = Modifier.padding(top = 10.dp))
    } else {
        Row(Modifier.fillMaxWidth().padding(top = 10.dp).horizontalScroll(rememberScrollState()),
            horizontalArrangement = Arrangement.spacedBy(6.dp)) {
            tabs.forEach { k ->
                val n = if (k == "post") s.list("post").size else s.counts[k] ?: 0
                TgChip("${TG_KIND_NAMES[k]} ${TgModel.fmtCount(n)}", s.kind == k) { tg.switchKind(s, k) }
            }
        }
    }
    val list = s.list()
    val scan = s.scans[s.kind]
    val busy = s.scanning.isNotEmpty()
    if (list.size > 30) {
        OutlinedTextField(s.filter, { s.filter = it }, singleLine = true, shape = RoundedCornerShape(12.dp),
            placeholder = { Text("筛选：标题、说明文字里的字", fontSize = 14.sp) },
            leadingIcon = { LIcon(LineIcons.Search, P.text3, 18.dp) },
            modifier = Modifier.fillMaxWidth().padding(top = 8.dp))
    }
    val rows = s.visible()
    val picked = s.picked()
    if (list.isNotEmpty()) {
        val allOn = rows.isNotEmpty() && rows.all { it.checked || it.state == TaskStatus.DONE } && rows.any { it.checked }
        Row(verticalAlignment = Alignment.CenterVertically, modifier = Modifier.fillMaxWidth().padding(top = 6.dp)) {
            Row(Modifier.clip(RoundedCornerShape(8.dp)).clickable { tg.setAll(s, !allOn) }.padding(end = 8.dp),
                verticalAlignment = Alignment.CenterVertically) {
                Checkbox(allOn, { tg.setAll(s, it) }, colors = tgChecks())
                Text("全选", fontSize = 14.sp, color = P.text)
            }
            Spacer(Modifier.weight(1f))
            val size = picked.sumOf { maxOf(0L, it.size) }
            Text(if (picked.isEmpty()) "还没有勾选" else "已选 ${picked.size} 个（${fmtSize(size)}）", fontSize = 12.sp, color = P.text3)
        }
        Column(Modifier.fillMaxWidth().clip(RoundedCornerShape(12.dp)).border(1.dp, P.border, RoundedCornerShape(12.dp))
            .padding(vertical = 4.dp)) {
            var limit by remember(s, s.kind) { mutableIntStateOf(100) }
            rows.take(limit).forEach { item -> key(item.id) { TgItemRow(s, item, vm) } }
            if (rows.size > limit) TextButton(onClick = { limit += 300 }, modifier = Modifier.align(Alignment.CenterHorizontally)) {
                Text("还有 ${rows.size - limit} 个，显示更多", color = P.text2)
            }
        }
    } else if (s.kind != "post") {
        Text(when {
            busy -> "正在扫描…"
            scan?.done == true -> "没有找到可以下载的${TG_KIND_NAMES[s.kind]}"
            else -> ""
        }, fontSize = 13.sp, color = P.text3, modifier = Modifier.padding(top = 10.dp))
    }
    // 扫描：先扫最新的 100 个，不够再继续
    if (s.kind != "post" && (s.counts[s.kind] ?: 0) > 0) {
        val total = scan?.total?.takeIf { it > 0 } ?: s.counts[s.kind] ?: 0
        val loaded = scan?.loaded ?: 0
        val left = maxOf(0, total - loaded)
        val done = scan?.done == true || (scan != null && left == 0)
        Row(Modifier.fillMaxWidth().padding(top = 8.dp), verticalAlignment = Alignment.CenterVertically) {
            if (busy) {
                Spark(16.dp, busy = true)
                Spacer(Modifier.width(8.dp))
                Text(s.scanNote.ifEmpty { "正在扫描${TG_KIND_NAMES[s.scanning]}…" }, fontSize = 13.sp, color = P.text2,
                    modifier = Modifier.weight(1f))
                TextButton(onClick = { tg.stopScan(s) }) { Text("停止", color = P.text2) }
            } else if (!done) {
                Column(Modifier.weight(1f)) {
                    Text("已扫描 $loaded / $total（从最新的开始）", fontSize = 12.sp, color = P.text3)
                    Spacer(Modifier.height(6.dp))
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        OutlineButton("继续扫描 ${minOf(TG_BATCH, left).takeIf { it > 0 } ?: TG_BATCH} 个") { tg.scan(s, s.kind, TG_BATCH) }
                        if (left > TG_BATCH) OutlineButton("全部（还有 $left 个）") { tg.scan(s, s.kind, 0) }
                    }
                }
            } else if (loaded > 0) {
                Text("已扫描全部 $loaded 个", fontSize = 12.sp, color = P.text3)
            }
        }
    }
    Row(Modifier.fillMaxWidth().padding(top = 10.dp), verticalAlignment = Alignment.CenterVertically) {
        RoundIcon(LineIcons.X, { tg.remove(s) }, size = 38.dp, iconSize = 19.dp)
        Spacer(Modifier.width(6.dp))
        Text(if (s.adding) "正在添加…" else "存到 下载/${Storage.FOLDER}/Telegram", fontSize = 12.sp,
            color = if (s.adding) P.brand else P.text4, maxLines = 1, overflow = TextOverflow.Ellipsis, modifier = Modifier.weight(1f))
        Spacer(Modifier.width(6.dp))
        PrimaryButton(if (picked.size > 1) "下载 ${picked.size} 个" else "下载", icon = LineIcons.Download,
            enabled = picked.isNotEmpty() && !s.adding) { tg.download(s) }
    }
}

/** 文件列表的一行：勾选框 + 缩略图 + 标题（两行）+ 时长 · 分辨率 · 大小 · 日期。点一下勾选，长按有更多操作 */
@OptIn(ExperimentalFoundationApi::class)
@Composable
private fun TgItemRow(s: TgShare, it: TgItem, vm: MainViewModel) {
    val ctx = LocalContext.current
    var menu by remember { mutableStateOf(false) }
    val dim = it.state == TaskStatus.DONE || it.state == TaskStatus.QUEUED
    Box {
        Row(Modifier.fillMaxWidth().combinedClickable(onClick = { it.checked = !it.checked }, onLongClick = { menu = true })
            .padding(end = 10.dp, top = 4.dp, bottom = 4.dp), verticalAlignment = Alignment.CenterVertically) {
            Checkbox(it.checked, { v -> it.checked = v }, colors = tgChecks())
            val thumb = it.thumb
            Box(Modifier.size(width = 72.dp, height = 42.dp).clip(RoundedCornerShape(6.dp)).background(P.subtle),
                contentAlignment = Alignment.Center) {
                if (thumb != null) Image(thumb, null, Modifier.fillMaxSize(), contentScale = ContentScale.Crop,
                    filterQuality = FilterQuality.Low)
                else LIcon(kindIcon(it.kind, it.name), P.text3, 20.dp)
            }
            Spacer(Modifier.width(10.dp))
            Column(Modifier.weight(1f)) {
                Text(if (it.open && it.caption.isNotEmpty()) it.caption else it.title, fontSize = 14.sp, lineHeight = 19.sp,
                    color = if (dim) P.text3 else P.text, maxLines = if (it.open) 12 else 2, overflow = TextOverflow.Ellipsis)
                val res = if (it.height > 0 && it.kind in setOf("video", "round", "file")) "${minOf(it.height, it.width.takeIf { w -> w > 0 } ?: it.height)}p" else ""
                val bits = listOf(tgDur(it.duration), res, fmtSize(it.size),
                    tgDate(it.date)).filter { b -> b.isNotEmpty() }
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Text(bits.joinToString(" · "), fontSize = 12.sp, color = P.text3, maxLines = 1, overflow = TextOverflow.Ellipsis,
                        modifier = Modifier.weight(1f, fill = false))
                    when (it.state) {
                        TaskStatus.DONE -> Text("  已下载", fontSize = 12.sp, color = P.ok, maxLines = 1)
                        TaskStatus.QUEUED -> Text("  已加入下载", fontSize = 12.sp, color = P.brand, maxLines = 1)
                    }
                }
            }
        }
        DropdownMenu(menu, { menu = false }, containerColor = P.surface, shape = RoundedCornerShape(14.dp)) {
            val url = s.messageUrl(it)
            DropdownMenuItem(text = { Text("只勾选这一个", color = P.text, fontSize = 15.sp) },
                leadingIcon = { LIcon(LineIcons.Check, P.text2, 19.dp) }, onClick = { menu = false; vm.tg.only(s, it) })
            if (it.caption.isNotEmpty()) DropdownMenuItem(text = { Text(if (it.open) "收起说明文字" else "展开说明文字", color = P.text, fontSize = 15.sp) },
                leadingIcon = { LIcon(LineIcons.FileText, P.text2, 19.dp) }, onClick = { menu = false; it.open = !it.open })
            if (url.isNotEmpty()) {
                DropdownMenuItem(text = { Text("复制消息链接", color = P.text, fontSize = 15.sp) },
                    leadingIcon = { LIcon(LineIcons.Copy, P.text2, 19.dp) },
                    onClick = { menu = false; copyText(ctx, url); vm.toast("已复制") })
                DropdownMenuItem(text = { Text("在 Telegram 里打开", color = P.text, fontSize = 15.sp) },
                    leadingIcon = { LIcon(LineIcons.External, P.text2, 19.dp) }, onClick = { menu = false; openUrl(ctx, url) })
            }
        }
    }
}

// ================================================================ 登录

@Composable
fun TgLoginDialog(l: TgLogin, vm: MainViewModel) {
    val ctx = LocalContext.current
    val tg = vm.tg
    LaunchedEffect(l) {
        while (true) {
            delay(1000)
            tg.poll(l)
        }
    }
    var phone by remember(l) { mutableStateOf("") }
    var code by remember(l) { mutableStateOf("") }
    var pw by remember(l) { mutableStateOf("") }
    var apiId by remember(l) { mutableStateOf("") }
    var apiHash by remember(l) { mutableStateOf("") }
    AlertDialog(onDismissRequest = { tg.cancelLogin() }, containerColor = P.surface, shape = RoundedCornerShape(22.dp),
        title = { Text("登录 Telegram", color = P.text, fontSize = 18.sp) },
        text = {
            FitAboveKeyboard()
            Column(Modifier.verticalScroll(rememberScrollState())) {
                when {
                    l.stage == "password" -> {
                        Text("这个账号开了两步验证，请输入你设置的密码" + (if (l.hint.isNotEmpty()) "（提示：${l.hint}）" else "") + "。",
                            fontSize = 14.sp, color = P.text2, lineHeight = 20.sp)
                        Spacer(Modifier.height(10.dp))
                        OutlinedTextField(pw, { pw = it }, singleLine = true, shape = RoundedCornerShape(12.dp),
                            placeholder = { Text("两步验证密码") }, visualTransformation = PasswordVisualTransformation(),
                            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password), modifier = Modifier.fillMaxWidth())
                    }
                    l.mode == "api" -> {
                        val st = tg.status
                        Text((if (st.optBoolean("builtinApi")) "软件里已经内置了 API 凭据，一般不用改。"
                            else "Telegram 要求每个软件用自己的「API 凭据」登录，这个版本里没有内置，需要申请一个（免费）：") +
                            "\n在电脑浏览器打开 my.telegram.org，用 Telegram 手机号登录（验证码发到 Telegram App 里）→ " +
                            "API development tools → 应用名随便填，平台选 Android → 把 api_id 和 api_hash 填到下面。",
                            fontSize = 13.sp, color = P.text2, lineHeight = 19.sp)
                        Spacer(Modifier.height(10.dp))
                        OutlinedTextField(apiId, { apiId = it.filter { c -> c.isDigit() }.take(12) }, singleLine = true,
                            shape = RoundedCornerShape(12.dp), placeholder = { Text("api_id（数字）") },
                            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number), modifier = Modifier.fillMaxWidth())
                        Spacer(Modifier.height(8.dp))
                        OutlinedTextField(apiHash, { apiHash = it.trim().take(40) }, singleLine = true, shape = RoundedCornerShape(12.dp),
                            placeholder = { Text("api_hash（32 位）") }, modifier = Modifier.fillMaxWidth())
                        Row(horizontalArrangement = Arrangement.spacedBy(4.dp)) {
                            TextButton(onClick = { openUrl(ctx, "https://my.telegram.org/apps") }) { Text("打开 my.telegram.org", color = P.accent) }
                            if (st.optBoolean("builtinApi") && st.optBoolean("customApi"))
                                TextButton(onClick = { tg.setApi(l, "", "", reset = true) }) { Text("改回内置的", color = P.text2) }
                        }
                    }
                    l.mode == "qr" -> {
                        Box(Modifier.size(220.dp).align(Alignment.CenterHorizontally).clip(RoundedCornerShape(14.dp))
                            .background(Color.White), contentAlignment = Alignment.Center) {
                            val img = l.qr
                            if (img != null) Image(img, "登录二维码", Modifier.size(200.dp), contentScale = ContentScale.Fit,
                                filterQuality = FilterQuality.None)
                            else Spark(34.dp, busy = true)
                        }
                        Spacer(Modifier.height(10.dp))
                        Text("用另一台已经登录 Telegram 的手机或平板扫码：设置 → 设备 → 连接桌面设备。" +
                            "这台手机扫不了自己的屏幕，只有一台手机时请用手机号登录。", fontSize = 13.sp, color = P.text3, lineHeight = 19.sp)
                    }
                    else -> {
                        Text("手机号（带国家代码；中国大陆的 11 位号码可以直接填）", fontSize = 13.sp, color = P.text3)
                        // 有人以为要填手机短信里的验证码：发验证码之前就说清楚
                        if (l.stage != "code") Text("验证码一般不是短信：Telegram 会把它发到你已经登录的 Telegram App 里（一条来自官方账号「Telegram」的消息），去 App 里看", fontSize = 13.sp, color = P.text3, lineHeight = 19.sp,
                            modifier = Modifier.padding(top = 4.dp))
                        Spacer(Modifier.height(6.dp))
                        OutlinedTextField(phone, { phone = it.take(24) }, singleLine = true, shape = RoundedCornerShape(12.dp),
                            placeholder = { Text("+86 138 0000 0000") }, enabled = l.stage != "code",
                            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Phone), modifier = Modifier.fillMaxWidth())
                        if (l.stage == "code") {
                            Spacer(Modifier.height(10.dp))
                            Text(when (l.codeVia) {
                                "sms" -> "验证码已通过短信发到这个号码"
                                "call" -> "Telegram 会打电话告诉你验证码"
                                "email" -> "验证码已发到这个账号绑定的邮箱"
                                "fragment" -> "验证码已发到 Fragment 的匿名号码"
                                else -> "验证码已发到这个号码登录着的 Telegram App 里（不是短信）：切到 Telegram 看一下，再回来填"
                            } + if (l.codeLen > 0) "（${l.codeLen} 位）" else "", fontSize = 13.sp, color = P.text2, lineHeight = 19.sp)
                            Spacer(Modifier.height(6.dp))
                            OutlinedTextField(code, { code = it.filter { c -> c.isLetterOrDigit() }.take(16) }, singleLine = true,
                                shape = RoundedCornerShape(12.dp), placeholder = { Text("验证码") },
                                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number), modifier = Modifier.fillMaxWidth())
                            if (l.nextVia.isNotEmpty()) TextButton(onClick = { tg.resendCode(l) }) {
                                Text(when (l.nextVia) { "sms" -> "改发短信"; "call" -> "改打电话"; else -> "重新发送" }, color = P.text2)
                            }
                        }
                    }
                }
                if (l.status.isNotEmpty()) {
                    Spacer(Modifier.height(8.dp))
                    Text(l.status, fontSize = 13.sp, color = if (l.error) P.err else P.text2, lineHeight = 18.sp)
                }
                Spacer(Modifier.height(8.dp))
                Text("登录信息加密保存在本机 App 里（密钥由 Android Keystore 保管），只用来读取你打开的频道和下载文件，" +
                    "不会发消息、不会改动账号。在 Telegram 的「设备」里可以随时退出这次登录。", fontSize = 12.sp, color = P.text4, lineHeight = 17.sp)
                if (l.stage != "password") Row {
                    if (l.mode != "phone") TextButton(onClick = { tg.setMode(l, "phone") }) { Text("手机号登录", color = P.text2, fontSize = 13.sp) }
                    if (l.mode != "qr") TextButton(onClick = { tg.setMode(l, "qr") }) { Text("扫码登录", color = P.text2, fontSize = 13.sp) }
                    if (l.mode != "api") TextButton(onClick = { tg.setMode(l, "api") }) { Text("API 凭据", color = P.text2, fontSize = 13.sp) }
                }
            }
        },
        confirmButton = {
            when {
                l.stage == "password" -> TextButton(enabled = pw.isNotEmpty() && !l.busy, onClick = { tg.password(l, pw) }) {
                    Text("确定", color = P.accent) }
                l.mode == "api" -> TextButton(enabled = apiId.isNotEmpty() && apiHash.length >= 32, onClick = { tg.setApi(l, apiId, apiHash) }) {
                    Text("保存", color = P.accent) }
                l.mode == "qr" -> if (l.error) TextButton(onClick = { tg.requestQr(l) }) { Text("重试", color = P.accent) }
                l.stage == "code" -> TextButton(enabled = code.isNotEmpty() && !l.busy, onClick = { tg.signIn(l, code) }) {
                    Text("登录", color = P.accent) }
                else -> TextButton(enabled = phone.isNotBlank() && !l.busy, onClick = { tg.sendCode(l, phone) }) {
                    Text("发送验证码", color = P.accent) }
            }
        },
        dismissButton = { TextButton(onClick = { tg.cancelLogin() }) { Text("取消", color = P.text2) } })
}

// ================================================================ 我的 Telegram 对话

@Composable
fun TgPickerDialog(p: TgPicker, vm: MainViewModel) {
    Dialog(onDismissRequest = { vm.tg.picker = null }, properties = DialogProperties(usePlatformDefaultWidth = false)) {
        Surface(Modifier.fillMaxSize(), color = P.bg) {
            Column(Modifier.fillMaxSize().systemBarsPadding()) {
                TopBar("我的 Telegram 对话", { vm.tg.picker = null })
                Text("频道、群组、用过的机器人和收藏夹（Saved Messages）。和朋友的私聊不在这里：想下载里面的文件，先在 Telegram 里转发到收藏夹。",
                    fontSize = 13.sp, lineHeight = 19.sp, color = P.text3, modifier = Modifier.padding(start = 18.dp, end = 18.dp, bottom = 10.dp))
                OutlinedTextField(p.search, { p.search = it }, singleLine = true, shape = RoundedCornerShape(12.dp),
                    placeholder = { Text("搜索名称或 @用户名") }, leadingIcon = { LIcon(LineIcons.Search, P.text3, 18.dp) },
                    modifier = Modifier.fillMaxWidth().padding(horizontal = 14.dp))
                val list = p.dialogs
                val q = p.search.trim().lowercase().removePrefix("@")
                Box(Modifier.weight(1f).fillMaxWidth()) {
                    when {
                        p.error.isNotEmpty() -> Text(p.error, color = P.err, fontSize = 14.sp, modifier = Modifier.padding(20.dp))
                        list == null -> Column(Modifier.align(Alignment.Center), horizontalAlignment = Alignment.CenterHorizontally) {
                            Spark(30.dp, busy = true)
                            Spacer(Modifier.height(10.dp))
                            Text("正在读取…", color = P.text3, fontSize = 14.sp)
                        }
                        else -> LazyColumn(contentPadding = PaddingValues(vertical = 8.dp)) {
                            val shown = if (q.isEmpty()) list else list.filter {
                                q in (it.optString("title") + " " + it.optString("username")).lowercase()
                            }
                            items(shown, key = { "${it.optString("kind")}${it.optLong("id")}" }) { d ->
                                val url = d.optString("url")
                                val on = url in p.checked
                                val avatar = remember(url) { dataUriBitmap(d.optString("avatar")) }
                                Row(Modifier.fillMaxWidth().clickable { if (on) p.checked.remove(url) else p.checked.add(url) }
                                    .padding(horizontal = 10.dp, vertical = 6.dp), verticalAlignment = Alignment.CenterVertically) {
                                    Checkbox(on, { v -> if (v) p.checked.add(url) else p.checked.remove(url) }, colors = tgChecks())
                                    Box(Modifier.size(40.dp).clip(CircleShape).background(P.subtle), contentAlignment = Alignment.Center) {
                                        if (avatar != null) Image(avatar, null, Modifier.fillMaxSize(), contentScale = ContentScale.Crop)
                                        else LIcon(if (url == TgModel.SAVED_URL) LineIcons.Bookmark else LineIcons.BrandTelegram, P.text3, 22.dp)
                                    }
                                    Spacer(Modifier.width(12.dp))
                                    Column(Modifier.weight(1f)) {
                                        Text(d.optString("title"), fontSize = 15.sp, color = P.text, maxLines = 1, overflow = TextOverflow.Ellipsis)
                                        val user = d.optString("username")
                                        val bits = listOfNotNull(peerLabel(d.optString("kind"), user),
                                            d.optInt("members").takeIf { it > 0 }?.let { "${TgModel.fmtCount(it)} 人" },
                                            if (user.isNotEmpty()) "@$user" else null)
                                        Text(bits.joinToString(" · "), fontSize = 12.sp, color = P.text3, maxLines = 1,
                                            overflow = TextOverflow.Ellipsis)
                                    }
                                }
                            }
                        }
                    }
                }
                Row(Modifier.fillMaxWidth().padding(14.dp), verticalAlignment = Alignment.CenterVertically) {
                    Text(if (list != null) "共 ${list.size} 个" else "", fontSize = 13.sp, color = P.text3, modifier = Modifier.weight(1f))
                    PrimaryButton(if (p.checked.size > 1) "打开 ${p.checked.size} 个" else "打开", enabled = p.checked.isNotEmpty()) {
                        vm.tg.openPicked(p)
                    }
                }
            }
        }
    }
}

// ================================================================ 设置：Telegram 账号

@Composable
fun TgAccountRows(vm: MainViewModel) {
    val tg = vm.tg
    val st = tg.status
    var confirm by remember { mutableStateOf(false) }
    LaunchedEffect(Unit) { tg.refreshStatus() }
    val user = st.optJSONObject("user")
    val logged = st.optBoolean("loggedIn") && user != null
    SettingsRow(LineIcons.BrandTelegram, "Telegram", when {
        !PanEngine.alive -> PanEngine.error.ifEmpty { "解析组件正在启动…" }
        logged -> "已登录：" + listOf(user!!.optString("name"), user.optString("username").let { if (it.isNotEmpty()) "@$it" else "" },
            user.optString("phone"), if (user.optBoolean("premium")) "Premium 会员" else "").filter { it.isNotEmpty() }.joinToString(" · ")
        else -> "下载频道、群组、机器人发的视频和文件要先登录（公开频道也要）"
    }, subtitleColor = if (logged) P.ok else null, divider = logged,
        onClick = { if (logged) confirm = true else tg.startLogin() }) {
        Text(if (logged) "退出" else "登录", color = if (logged) P.text3 else P.accent, fontSize = 14.sp)
    }
    if (logged) SettingsRow(LineIcons.List, "我的 Telegram 对话", "频道、群组、机器人和收藏夹：在这里直接选", divider = false,
        subtitleIsTip = true, onClick = { tg.openPicker() }) {
        LIcon(LineIcons.ChevronRight, P.text3, 18.dp)
    }
    if (confirm) AlertDialog(onDismissRequest = { confirm = false }, containerColor = P.surface, shape = RoundedCornerShape(22.dp),
        title = { Text("退出 Telegram 登录？", color = P.text, fontSize = 18.sp) },
        text = { Text("本机保存的登录信息会被删除，Telegram 的「设备」列表里也不会再有这台手机。正在下载的 Telegram 文件会暂停，" +
            "重新登录后可以继续。", color = P.text2, fontSize = 14.sp) },
        confirmButton = { TextButton(onClick = { confirm = false; tg.logout() }) { Text("退出", color = P.err) } },
        dismissButton = { TextButton(onClick = { confirm = false }) { Text("取消", color = P.text2) } })
}
