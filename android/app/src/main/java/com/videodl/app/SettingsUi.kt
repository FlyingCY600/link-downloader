package com.videodl.app

import android.content.Context
import android.content.Intent
import android.net.Uri
import androidx.activity.compose.BackHandler
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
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
import androidx.compose.ui.window.Dialog
import coil3.compose.AsyncImage
import kotlinx.coroutines.launch

@Composable
internal fun DownloadOptionRows(vm: MainViewModel) {
    val tips = LocalShowTips.current
    SettingsRow(LineIcons.Monitor, "编码偏好", when (vm.codecPref) {
            "quality" -> "同一清晰度优先选 AV1 / H.265：画质差不多，文件小一半左右；很老的手机、电视可能放不了"
            "best" -> "同一清晰度选码率最高的版本，不管是什么编码：文件最大，画质最稳妥"
            in MainViewModel.CODECS -> "这个清晰度有 ${MainViewModel.CODECS[vm.codecPref]} 就选它，没有的按「兼容」选；这台手机放不了的编码不会列出来"
            else -> "同一清晰度优先选 H.264：文件稍大，但任何手机、电脑、电视都能放"
        }, subtitleIsTip = true, divider = vm.codecPref !in MainViewModel.CODECS) {
        Choice(listOf("compat" to "兼容", "quality" to "体积", "best" to "画质", "pick" to "指定"),
            if (vm.codecPref in MainViewModel.CODECS) "pick" else vm.codecPref) { vm.chooseCodecPref(if (it == "pick") "h264" else it) }
    }
    if (vm.codecPref in MainViewModel.CODECS) SettingsRow(null, "指定编码") {
        Choice(MainViewModel.CODECS.toList(), vm.codecPref) { vm.chooseCodecPref(it) }
    }
    SettingsRow(LineIcons.Sun, "显示 HDR / 杜比视界版本", if (vm.showHdr)
                "开：清晰度列表里会多出 HDR、杜比视界版本。任何手机都能下载；要在支持 HDR 的屏幕上看，颜色才会更鲜艳"
                else "关：只列出普通版本。如果视频只有 HDR 版本，会提示到这里打开", subtitleIsTip = true) {
        Switch(vm.showHdr, { vm.toggleShowHdr(it) })
    }
    SettingsRow(LineIcons.Link, "每个文件的连接数", "下载视频时同时用几条连接分段下载：越多一般越快；网络差或经常失败时调小",
        subtitleIsTip = true) {
        Choice(listOf(1 to "1", 4 to "4", 8 to "8", 16 to "16"), vm.connections) { vm.chooseConnections(it) }
    }
    SettingsRow(LineIcons.Subtitles, "同时下载字幕", "视频有中文或原语言字幕时一起下载，存在「字幕」文件夹里", subtitleIsTip = true) {
        Switch(vm.wantSubs, { vm.toggleSubs(it) })
    }
    SettingsRow(LineIcons.Image, "同时保存封面", "把视频封面原图存到相册", subtitleIsTip = true) {
        Switch(vm.wantCover, { vm.toggleCover(it) })
    }
    SettingsRow(LineIcons.Music, "仅音频", "解析出来默认选声音，只下载音频。没有单独音轨的会先下视频再取出声音；没有声音的视频、图文不受影响",
        subtitleIsTip = true) {
        Switch(vm.wantAudioOnly, { vm.toggleAudioOnly(it) })
    }
    if (vm.cloud.loggedIn) {
        SettingsRow(LineIcons.CloudUp, "同时上传到谷歌云盘", "下载完成后自动上传。已经下好的视频，长按它选「上传到谷歌云盘」", subtitleIsTip = true) {
            Switch(vm.cloud.uploadOnDownload, { vm.cloud.chooseUploadOnDownload(it) })
        }
    }
    // 这一行的小字前半是状态（开 / 关），后半是解释：关掉「显示功能说明」后只留状态
    SettingsRow(LineIcons.Danmaku, "B站弹幕版", if (vm.wantDanmaku) "开" + (if (tips) "：把弹幕画进视频里，任何播放器都能看到弹幕；下载完要多等一会儿生成" else "")
                else "关" + (if (tips) "：只下载原视频，不带弹幕" else ""), divider = vm.wantDanmaku) {
        Switch(vm.wantDanmaku, { vm.toggleDanmaku(it) })
    }
    if (vm.wantDanmaku) {
        SettingsRow(null, "弹幕显示范围", "弹幕挡画面就调小：滚动和顶部的弹幕只出现在画面上方这么大的范围里，底部弹幕还在最下面、行数一样变少；放不下的不显示",
            subtitleIsTip = true) {
            Choice(MainViewModel.DANMAKU_AREAS.toList(), vm.danmakuArea) { vm.chooseDanmakuArea(it) }
        }
        SettingsRow(null, "弹幕流畅度", "只影响弹幕滚动有多顺滑，视频画面不变" +
                if (vm.danmakuFps == 120) "。120 帧在高刷屏上更顺，文件更大、生成更久" else "", subtitleIsTip = true) {
            FpsChoice(vm.danmakuFps) { vm.chooseDanmakuFps(it) }
        }
        // 能播放 120 帧和能编码 4K 120 帧是两回事：手机的 H.264 编码器在 4K 下一般只到 60 帧
        if (vm.danmakuFps == 120) {
            SettingsRow(null, "4K 等高分辨率视频", if (vm.danmakuPreferFps) "手机编不了原分辨率的 120 帧时：保持 120 帧，弹幕版的分辨率降一档"
                    else "手机编不了原分辨率的 120 帧时：保持分辨率，弹幕降为 60 帧", subtitleIsTip = true) {
                Choice(listOf(false to "保持分辨率", true to "保持 120 帧"), vm.danmakuPreferFps) { vm.chooseDanmakuPreferFps(it) }
            }
        }
        SettingsRow(null, "弹幕版编码", if (vm.danmakuHevc) "手机的 H.264 编码器跑不了时改用 H.265（如 4K 120 帧）；很老的电视、电脑可能放不了 H.265"
                else "只用 H.264，任何设备都能放", subtitleIsTip = true, divider = false) {
            Choice(listOf(false to "兼容优先", true to "允许 H.265"), vm.danmakuHevc) { vm.chooseDanmakuHevc(it) }
        }
    }
}

/** 设置 → 下载 → 保存位置：默认「下载/链接解析下载器」/「影片/链接解析下载器」/ 自己选的文件夹（可以是隐藏文件夹） */
@Composable
private fun SaveLocationRows(vm: MainViewModel) {
    LaunchedEffect(Unit) { vm.refreshSaveLocation() }
    val pickTree = rememberLauncherForActivityResult(ActivityResultContracts.OpenDocumentTree()) { uri ->
        if (uri != null) vm.onSaveTreePicked(uri)
    }
    val loc = vm.saveLocation
    val treeOk = vm.saveTreeLabel.isNotEmpty()
    @Composable
    fun mark(on: Boolean) { if (on) LIcon(LineIcons.Check, P.accent, 20.dp) else Spacer(Modifier.size(20.dp)) }
    SettingsRow(LineIcons.Download, "下载（默认）", "「下载/${Storage.FOLDER}」，文件管理里好找；个别手机的相册不显示这里的视频",
        onClick = { vm.chooseSaveLocation("download") }) { mark(loc == "download") }
    SettingsRow(LineIcons.Film, "影片", "「影片/${Storage.FOLDER}」（Movies）：相册里一定能看到下载的视频",
        onClick = { vm.chooseSaveLocation("movies") }) { mark(loc == "movies") }
    SettingsRow(LineIcons.Folder, "自己选文件夹",
        when {
            loc == "tree" && !treeOk -> "之前选的文件夹用不了了（可能被删了），现在先存到「下载/${Storage.FOLDER}」。点这里重新选"
            treeOk -> "${vm.saveTreeLabel}\n点这里换一个文件夹"
            else -> "点这里选。可以新建、选择「.」开头的隐藏文件夹，相册不会显示里面的东西"
        },
        subtitleColor = if (loc == "tree" && !treeOk) P.warn else null,
        divider = loc == "tree" && treeOk,
        onClick = { pickTree.launch(null) }) { mark(loc == "tree" && treeOk) }
    if (loc == "tree" && treeOk) {
        SettingsRow(LineIcons.EyeOff, "不让相册显示", "在这个文件夹里放一个 .nomedia：相册、音乐 App 不显示里面的视频和图片，" +
                "文件管理里照样能看到。「.」开头的文件夹本来就不显示", divider = false) {
            Switch(vm.saveHide, { vm.toggleSaveHide(it) })
        }
    }
    Text("网盘、磁力和 Telegram 下载的文件还在「下载/${Storage.FOLDER}」里；改保存位置只影响以后的下载",
        fontSize = 12.sp, color = P.text3, lineHeight = 17.sp, modifier = Modifier.padding(start = 16.dp, end = 16.dp, bottom = 12.dp))
}

/** 设置 → 个人与外观 → 字号与字体 */
@Composable
private fun FontRows(vm: MainViewModel) {
    var picking by remember { mutableStateOf("latin") }
    val pick = rememberLauncherForActivityResult(ActivityResultContracts.OpenDocument()) { uri ->
        if (uri != null) vm.importFont(picking, uri)
    }
    SettingsRow(null, "整体字号", "整个 App 的文字在系统字号的基础上再放大 / 缩小，改了马上生效") {
        Stepper(vm.fontScale) { vm.changeFontScale(it) }
    }
    SettingsRow(null, "侧边栏字号", "在整体字号的基础上，再单独调侧边栏（分区、最近下载）") {
        Stepper(vm.sideFontScale) { vm.changeSideFontScale(it) }
    }
    for ((kind, title, desc) in listOf(Triple("latin", "英文字体", "界面里的英文和数字用它，中文仍用手机系统字体"),
                                       Triple("serif", "标题字体", "首页问候语等标题的英文部分用它"))) {
        val name = vm.fontNames[kind].orEmpty()
        SettingsRow(null, title, (if (name.isEmpty()) "默认（自带的开源字体）" else name) +
                (if (LocalShowTips.current) "\n点一下导入手机里的 .ttf / .otf 字体；$desc" else ""),
            divider = kind == "latin", onClick = {
                picking = kind
                pick.launch(arrayOf("font/ttf", "font/otf", "font/*", "application/x-font-ttf", "application/vnd.ms-opentype",
                    "application/octet-stream"))
            }) {
            if (name.isNotEmpty()) TextButton(onClick = { vm.resetFont(kind) }) { Text("恢复默认", color = P.text2) }
            else LIcon(LineIcons.ChevronRight, P.text3, 18.dp)
        }
    }
}

/** 字号：A− 百分比 A+（每次 10%，80% ～ 160%） */
@Composable
private fun Stepper(value: Int, onChange: (Int) -> Unit) {
    Row(Modifier.clip(RoundedCornerShape(10.dp)).background(P.subtle).padding(3.dp), verticalAlignment = Alignment.CenterVertically) {
        for ((label, delta) in listOf("A−" to -10, "" to 0, "A+" to 10)) {
            if (delta == 0) {
                Text("$value%", fontSize = 13.sp, color = P.text, modifier = Modifier.padding(horizontal = 8.dp))
                continue
            }
            val enabled = (value + delta) in 80..160
            Box(Modifier.clip(RoundedCornerShape(8.dp)).clickable(enabled = enabled) { onChange(value + delta) }
                .padding(horizontal = 10.dp, vertical = 6.dp)) {
                Text(label, fontSize = 14.sp, fontWeight = FontWeight.SemiBold, color = if (enabled) P.text else P.text4)
            }
        }
    }
}

/** 两个选项的小胶囊：60 / 120 帧 */
@Composable
private fun FpsChoice(value: Int, onChange: (Int) -> Unit) =
    Choice(listOf(60 to "60 帧", 120 to "120 帧"), value, onChange)

/** 几个选项的小胶囊（[options]：值 to 显示的文字） */
@Composable
fun <T> Choice(options: List<Pair<T, String>>, value: T, onChange: (T) -> Unit) {
    // 系统字体调大时放不下的会折成两行：几个选项一样高、文字居中
    Row(Modifier.height(IntrinsicSize.Min).clip(RoundedCornerShape(10.dp)).background(P.subtle).padding(3.dp)) {
        for ((v, label) in options) {
            val on = value == v
            Box(Modifier.fillMaxHeight().clip(RoundedCornerShape(8.dp)).background(if (on) P.surface else Color.Transparent)
                .clickable { if (!on) onChange(v) }.padding(horizontal = 12.dp, vertical = 6.dp), contentAlignment = Alignment.Center) {
                Text(label, fontSize = 13.sp, color = if (on) P.text else P.text3, textAlign = TextAlign.Center,
                    fontWeight = if (on) FontWeight.SemiBold else FontWeight.Normal)
            }
        }
    }
}

@Composable
internal fun BackgroundRows(vm: MainViewModel) {
    val ctx = LocalContext.current
    SettingsRow(LineIcons.Bell, "后台下载不限速", if (vm.bgUnrestricted) "已开启：锁屏后也全速下载" else "未开启：锁屏后可能被系统限速",
        subtitleColor = if (vm.bgUnrestricted) P.ok else P.warn, onClick = if (vm.bgUnrestricted) null else ({ requestUnrestricted(ctx, vm) })) {
        if (!vm.bgUnrestricted) Text("去开启", color = P.accent, fontSize = 14.sp)
    }
    SettingsRow(LineIcons.Signal, "用移动数据时", when (NetGuard.mode) {
            "continue" -> "照常下载：换到移动数据也不暂停（注意流量）"
            "wifi" -> "只用 Wi-Fi 下载：换到移动数据就暂停，连上 Wi-Fi 后自动继续"
            else -> "先问我：从 Wi-Fi 换到移动数据时先暂停所有下载，问你要不要继续用流量；连上 Wi-Fi 后自动继续"
        }) {
        Choice(listOf("ask" to "先问我", "continue" to "照常下载", "wifi" to "只用 Wi-Fi"), NetGuard.mode) { vm.chooseMeteredMode(it) }
    }
    val sites = vm.cookieSites
    val verified = sites.isNotEmpty() && sites.all { vm.loginStates[it.site]?.state == "ok" }
    val summary = if (sites.isEmpty()) {
        "未登录" + if (LocalShowTips.current) "：网站提示「需要登录」时，在这里登录" else ""
    } else websiteLoginSummary(sites, vm.loginStates)
    SettingsRow(LineIcons.Globe, "网站登录信息", summary, subtitleColor = if (verified) P.ok else null, divider = false,
        onClick = { vm.showCookieManager = true }) {
        LIcon(LineIcons.ChevronRight, P.text3, 18.dp)
    }
}

// ================================================================ 设置页（Claude 手机版设置的样子）

@Composable
internal fun SettingsScreen(vm: MainViewModel, chooseAvatar: () -> Unit, back: () -> Unit) {
    val ctx = LocalContext.current
    val login = rememberLauncherForActivityResult(ActivityResultContracts.StartActivityForResult()) {
        if (it.resultCode == android.app.Activity.RESULT_OK) vm.onBiliLoggedIn()
    }
    var accountMenu by remember { mutableStateOf(false) }
    var editName by remember { mutableStateOf(false) }
    var avatarMenu by remember { mutableStateOf(false) }
    var credits by remember { mutableStateOf(false) }
    val tips = LocalShowTips.current
    // 当前打开的分类；null = 设置首页（只列分类）
    var section by rememberSaveable { mutableStateOf<String?>(null) }
    BackHandler(enabled = section != null) { section = null }
    val sections = listOf(
        Triple("personal", "个人与外观", LineIcons.User) to "头像、称呼、浅色 / 深色、字号与字体",
        Triple("download", "下载", LineIcons.Download) to "清晰度偏好、HDR、字幕、封面、弹幕版",
        Triple("pan", "网盘与 Telegram", LineIcons.Folder) to "百度、夸克、123 云盘、PikPak 和 Telegram 账号，网盘下载速度",
        Triple("cloud", "谷歌云盘", LineIcons.CloudUp) to "把下载的文件备份到谷歌云盘",
        Triple("background", "后台与网站登录", LineIcons.Globe) to "锁屏后继续下载、用移动数据时、导入网站登录信息",
        Triple("core", "解析内核", LineIcons.Refresh) to "网站改版解析不了时，在这里更新",
        Triple("help", "新手帮助", LineIcons.Help) to "每个功能怎么用、常见问题、QQ 交流群",
        Triple("about", "关于", LineIcons.Info) to "版本、检查更新、QQ 群、GitHub",
    )
    val title = sections.firstOrNull { it.first.first == section }?.first?.second ?: "设置"
    Column(Modifier.fillMaxSize().statusBarsPadding().navigationBarsPadding()) {
        TopBar(title, onBack = { if (section != null) section = null else back() })
        Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(horizontal = 16.dp, vertical = 6.dp),
            verticalArrangement = Arrangement.spacedBy(20.dp)) {
            val b = vm.bili
            if (section == null) {
            // 账号卡片
            Box {
                Surface(shape = RoundedCornerShape(18.dp), color = P.surface, border = BorderStroke(1.dp, P.border),
                    modifier = Modifier.fillMaxWidth().clip(RoundedCornerShape(18.dp)).clickable {
                        if (b?.loggedIn == true) accountMenu = true else login.launch(Intent(ctx, BiliLoginActivity::class.java))
                    }) {
                    Row(Modifier.padding(16.dp), verticalAlignment = Alignment.CenterVertically) {
                        Avatar(if (b?.loggedIn == true) b.name else vm.nickname, 44.dp, image = vm.avatar)
                        Spacer(Modifier.width(14.dp))
                        Column(Modifier.weight(1f)) {
                            Text(when {
                                b?.loggedIn == true -> b.name
                                b?.expired == true -> "B站登录已失效"
                                else -> "未登录 B站"
                            }, fontSize = 17.sp, fontWeight = FontWeight.SemiBold, color = P.text, maxLines = 1, overflow = TextOverflow.Ellipsis)
                            Text(if (b?.loggedIn == true) "B站账号 · 点击管理" else "扫码登录，解锁 1080P 高码率 / 4K 等大会员画质",
                                fontSize = 12.sp, color = P.text3)
                        }
                        if (b?.loggedIn == true && b.vipLabel.isNotEmpty()) Text(b.vipLabel, color = P.onPrimary, fontSize = 12.sp,
                            fontWeight = FontWeight.SemiBold, modifier = Modifier.clip(CircleShape).background(P.primary)
                                .padding(horizontal = 10.dp, vertical = 4.dp))
                        Spacer(Modifier.width(6.dp))
                        LIcon(LineIcons.ChevronRight, P.text3, 18.dp)
                    }
                }
                DropdownMenu(accountMenu, { accountMenu = false }, containerColor = P.surface, shape = RoundedCornerShape(14.dp)) {
                    MenuItem(LineIcons.Tv, "重新扫码登录") { accountMenu = false; login.launch(Intent(ctx, BiliLoginActivity::class.java)) }
                    MenuItem(LineIcons.LogOut, "退出 B站登录", P.err) { accountMenu = false; vm.logoutBili() }
                }
            }
            SettingsGroup {
                sections.forEachIndexed { i, (sec, desc) ->
                    SettingsRow(sec.third, sec.second, desc, divider = i < sections.lastIndex, subtitleIsTip = true,
                        onClick = { section = sec.first }) {
                        LIcon(LineIcons.ChevronRight, P.text3, 18.dp)
                    }
                }
            }
            // 这句是声明（不是官方作品），不属于功能说明，一直显示
            Text("这个软件的代码几乎全部由 Claude 编写。图标「星芒落点」和界面风格是向 Claude 应用致敬的原创设计，" +
                "不是 Anthropic 的官方作品，本项目与 Anthropic 没有任何官方关系。",
                fontSize = 12.sp, color = P.text3, lineHeight = 18.sp, modifier = Modifier.padding(horizontal = 6.dp))
            }
            if (section == "personal") {
            SettingsGroup("个人") {
                Box {
                    SettingsRow(LineIcons.User, "头像", if (vm.avatar != null) "已设置" + (if (tips) "：点一下更换图片或调整位置" else "")
                            else "未设置" + (if (tips) "：从相册选一张图片当头像" else ""),
                        onClick = { if (vm.avatar != null) avatarMenu = true else chooseAvatar() }) {
                        Avatar(if (b?.loggedIn == true) b.name else vm.nickname, 36.dp, image = vm.avatar)
                    }
                    DropdownMenu(avatarMenu, { avatarMenu = false }, containerColor = P.surface, shape = RoundedCornerShape(14.dp)) {
                        MenuItem(LineIcons.Image, "更换图片") { avatarMenu = false; chooseAvatar() }
                        MenuItem(LineIcons.Edit, "调整位置") { avatarMenu = false; vm.adjustAvatar() }
                        MenuItem(LineIcons.Trash, "移除头像", P.err) { avatarMenu = false; vm.removeAvatar() }
                    }
                }
                SettingsRow(LineIcons.Type, "首页怎么称呼你", vm.nickname.ifEmpty { "未设置：首页问候语里不带名字" }, divider = false,
                    onClick = { editName = true }) { LIcon(LineIcons.ChevronRight, P.text3, 18.dp) }
            }
            SettingsGroup("外观") {
                SettingsRow(LineIcons.Monitor, "主题", when (vm.themeMode) { "light" -> "浅色"; "dark" -> "深色"; else -> "跟随系统" }) {
                    Row(Modifier.clip(RoundedCornerShape(12.dp)).border(1.dp, P.borderStrong, RoundedCornerShape(12.dp)).padding(3.dp)) {
                        listOf("system" to LineIcons.Monitor, "light" to LineIcons.Sun, "dark" to LineIcons.Moon).forEach { (m, icon) ->
                            Box(Modifier.size(36.dp).clip(RoundedCornerShape(9.dp))
                                .background(if (vm.themeMode == m) P.selected else Color.Transparent)
                                .clickable { vm.changeTheme(m) }, contentAlignment = Alignment.Center) {
                                LIcon(icon, if (vm.themeMode == m) P.text else P.text3, 19.dp)
                            }
                        }
                    }
                }
                SettingsRow(null, "深色时用纯黑背景", if (vm.darkOled)
                        "开：深色模式下背景是纯黑，OLED 屏更省电。已调柔文字、减少滚动拖影，但长时间看仍比深灰更容易累"
                    else "关：深色模式用和 Claude 官方一样的深灰色，长时间看更舒服", subtitleIsTip = true) {
                    Switch(vm.darkOled, { vm.changeOled(it) })
                }
                SettingsRow(null, "显示功能说明", "关掉后，每个选项下面解释它是做什么的小字不再显示，界面更干净；" +
                        "状态（已登录、当前版本……）、错误和警告不受影响", subtitleIsTip = true, divider = false) {
                    Switch(vm.showTips, { vm.changeShowTips(it) })
                }
            }
            SettingsGroup("字号与字体") { FontRows(vm) }
            }
            if (section == "download") {
                SettingsGroup { DownloadOptionRows(vm) }
                Spacer(Modifier.height(16.dp))
                SettingsGroup("保存位置") { SaveLocationRows(vm) }
            }
            if (section == "pan") {
                LaunchedEffect(Unit) { vm.pan.refreshAccounts(check = true) }
                SettingsGroup("网盘账号") { PanAccountRows(vm) }
                Spacer(Modifier.height(16.dp))
                SettingsGroup("Telegram 账号") { TgAccountRows(vm) }
                SettingsGroup("网盘下载") { PanSettingRows(vm) }
            }
            if (section == "cloud") SettingsGroup { CloudRows(vm) }
            if (section == "background") SettingsGroup { BackgroundRows(vm) }
            if (section == "core") SettingsGroup { CoreRows(vm) }
            if (section == "help") HelpContent(vm)
            if (section == "about") SettingsGroup {
                val rel = vm.appRelease
                SettingsRow(LineIcons.Info, "版本", "链接解析下载器 ${vm.appVersion}" +
                        (if (vm.appCheckStatus.isNotEmpty()) " · ${vm.appCheckStatus}" else "") +
                        (if (rel == null) "\n点击检查新版本" else "\n点击查看新版本"),
                    subtitleColor = if (rel != null) P.accent else null,
                    onClick = { if (rel != null) vm.showAppUpdate = true else vm.checkApp() }) {
                    if (vm.appCheckBusy) CircularProgressIndicator(Modifier.size(18.dp), strokeWidth = 2.dp, color = P.text3)
                    else LIcon(LineIcons.ChevronRight, P.text3, 18.dp)
                }
                SettingsRow(null, "打开 App 时检查新版本", "有新版本时在首页顶部提示，也可以选择跳过这个版本", subtitleIsTip = true) {
                    Switch(vm.checkAppUpdate, { vm.changeCheckAppUpdate(it) })
                }
                SettingsRow(LineIcons.Chat, "QQ 交流群 $QQ_GROUP", "和其他用户、作者一起交流；遇到问题也可以在群里问",
                    onClick = { copyQq(ctx, vm) }) {
                    Text("复制群号", color = P.accent, fontSize = 14.sp)
                }
                SettingsRow(LineIcons.Github, "GitHub 项目主页", "更新说明、电脑版下载和源代码", subtitleIsTip = true,
                    onClick = { openWeb(ctx, GITHUB_URL) }) {
                    LIcon(LineIcons.External, P.text3, 18.dp)
                }
                SettingsRow(LineIcons.Heart, "致谢与开源许可", "yt-dlp、PanDL、FFmpeg、界面字体等", subtitleIsTip = true, divider = false,
                    onClick = { credits = true }) {
                    LIcon(LineIcons.ChevronRight, P.text3, 18.dp)
                }
            }
            Spacer(Modifier.height(20.dp))
        }
    }
    if (editName) {
        var name by remember { mutableStateOf(vm.nickname) }
        AlertDialog(onDismissRequest = { editName = false }, containerColor = P.surface, shape = RoundedCornerShape(22.dp),
            title = { Text("首页该怎么称呼你？", color = P.text, fontSize = 18.sp) },
            text = {
                FitAboveKeyboard()
                Column(Modifier.verticalScroll(rememberScrollState())) {
                    Text("显示在首页的问候语里，比如「晚上好，Moyer」。留空就只打招呼。", fontSize = 13.sp, color = P.text3)
                    Spacer(Modifier.height(12.dp))
                    OutlinedTextField(name, { name = it.take(20) }, singleLine = true, placeholder = { Text("例如：Moyer") },
                        shape = RoundedCornerShape(12.dp))
                }
            },
            confirmButton = { TextButton(onClick = { vm.changeNickname(name); editName = false }) { Text("保存", color = P.accent) } },
            dismissButton = { TextButton(onClick = { editName = false }) { Text("取消", color = P.text2) } })
    }
    var notices by remember { mutableStateOf(false) }
    if (notices) NoticeDialog { notices = false }
    if (credits) VdAlert(title = "致谢与开源许可",
        text = "· yt-dlp：视频解析核心（Unlicense）\n· PanDL 网盘下载器：网盘解析与下载核心（同一作者，Go 编写，已合并进本软件）\n" +
            "· FFmpeg：音视频处理（电脑版内置，GPL）\n" +
            "· Media3 / Compose / WebKit（AndroidX）、Coil：安卓界面与视频处理（Apache 2.0）\n" +
            "· Chaquopy：在安卓上运行 Python（MIT）\n· ZXing：识别二维码（Apache 2.0）\n· Hanken Grotesk、Source Serif 4：界面英文字体，截取拉丁字母后改名 VDSans / VDSerif（SIL Open Font License 1.1）\n" +
            "· B站、X、YouTube、抖音、快手、视频号、百度网盘、夸克网盘、123云盘、Mega、PikPak 的 logo 是各自的商标，只用来标识对应的分区",
        confirm = "查看许可原文", dismiss = "关闭", onConfirm = { credits = false; notices = true }, onDismiss = { credits = false })
}

@Composable
private fun NoticeDialog(close: () -> Unit) {
    val context = LocalContext.current
    var tab by rememberSaveable { mutableStateOf("android") }
    val paragraphs by produceState<List<String>>(emptyList(), tab) {
        value = emptyList()
        value = kotlinx.coroutines.withContext(kotlinx.coroutines.Dispatchers.IO) {
            runCatching {
                context.assets.open("notices/$tab.txt").bufferedReader(Charsets.UTF_8).use { reader ->
                    reader.readText().split("\n\n").filter { it.isNotBlank() }
                }
            }.getOrElse { listOf("未能读取随包许可，请检查安装文件。") }
        }
    }
    AlertDialog(onDismissRequest = close, containerColor = P.surface,
        title = { Text("随包许可原文", color = P.text) },
        text = {
            Column {
                Row {
                    for ((key, title) in listOf("android" to "安卓组件", "common" to "项目和共用组件")) {
                        TextButton(onClick = { tab = key }, enabled = tab != key) { Text(title) }
                    }
                }
                key(tab) {
                    LazyColumn(Modifier.weight(1f, fill = false)) {
                        items(paragraphs.size) { index ->
                            Text(paragraphs[index], color = P.text, fontSize = 13.sp, lineHeight = 19.sp,
                                modifier = Modifier.padding(bottom = 10.dp))
                        }
                    }
                }
            }
        }, confirmButton = { TextButton(onClick = close) { Text("关闭") } })
}

@Composable
internal fun VdAlert(title: String, text: String, confirm: String, danger: Boolean = false, dismiss: String? = "取消",
                    onConfirm: () -> Unit, onDismiss: () -> Unit) {
    AlertDialog(onDismissRequest = onDismiss, containerColor = P.surface, shape = RoundedCornerShape(22.dp),
        title = { Text(title, color = P.text, fontSize = 18.sp) },
        text = { Text(text, color = P.text2, fontSize = 14.sp, lineHeight = 21.sp, modifier = Modifier.verticalScroll(rememberScrollState())) },
        confirmButton = { TextButton(onClick = onConfirm) { Text(confirm, color = if (danger) P.err else P.accent) } },
        dismissButton = if (dismiss != null && confirm != "知道了") ({ TextButton(onClick = onDismiss) { Text(dismiss, color = P.text2) } }) else null)
}

// ================================================================ 登录信息 / 后台 / 封面 / 重复下载

@Composable
internal fun CookieManagerDialog(vm: MainViewModel) {
    val ctx = LocalContext.current
    val pick = rememberLauncherForActivityResult(ActivityResultContracts.OpenDocument()) { uri -> uri?.let { vm.importCookies(it) } }
    val login = rememberLauncherForActivityResult(ActivityResultContracts.StartActivityForResult()) {
        if (it.resultCode == android.app.Activity.RESULT_OK)
            vm.onSiteLoggedIn(it.data?.getStringExtra(SiteLoginActivity.RESULT_SAID) ?: "登录信息已保存")
    }
    var other by remember { mutableStateOf("") }
    LaunchedEffect(Unit) { vm.checkLogins() }
    // 固定列出的几个常用网站 + 登录 / 导入过的其它网站
    val saved = vm.cookieSites.associateBy { it.site }
    val rows = LOGIN_SITES.map { it to saved[it.key] } +
        vm.cookieSites.filter { c -> LOGIN_SITES.none { it.key == c.site } }.map { c -> loginSiteFor(c.site) to c }
    DisposableEffect(Unit) { onDispose { vm.loginNote = "" } }
    AlertDialog(
        onDismissRequest = { vm.showCookieManager = false }, containerColor = P.surface, shape = RoundedCornerShape(22.dp),
        title = { Text("网站登录信息", color = P.text, fontSize = 18.sp) },
        text = {
            FitAboveKeyboard()
            Column(Modifier.verticalScroll(rememberScrollState())) {
                if (vm.loginNote.isNotEmpty()) Text(vm.loginNote, fontSize = 13.sp, color = P.accent, lineHeight = 19.sp,
                    modifier = Modifier.padding(bottom = 8.dp))
                else if (LocalShowTips.current) Text("有些网站要登录才能下载。点「登录」在 App 里打开网站登录，登录信息加密保存在本机。",
                    fontSize = 12.sp, color = P.text3, lineHeight = 18.sp, modifier = Modifier.padding(bottom = 6.dp))
                rows.forEach { (site, s) ->
                    Row(verticalAlignment = Alignment.CenterVertically, modifier = Modifier.padding(vertical = 2.dp)) {
                        Column(Modifier.weight(1f)) {
                            Text((site?.name ?: s?.name ?: "") + if (site?.use.isNullOrEmpty()) "" else "（${site?.use}）", fontSize = 15.sp, color = P.text)
                            // 问过网站了：写登录有没有效；还没问到：写什么时候保存的
                            val st = s?.let { vm.loginStates[it.site] }
                            Text(when {
                                s == null -> "未登录"
                                st != null -> st.text
                                vm.checkingLogins -> "正在问网站认不认这个登录…"
                                else -> (if (s.ageDays > 0) "${s.ageDays} 天前保存" else "今天保存") + if (s.expired) " · 已过期" else ""
                            }, fontSize = 12.sp, lineHeight = 17.sp, color = if (st?.state == "bad") P.err else if (st?.state == "ok") P.ok else P.text3)
                        }
                        if (site != null && site.key != "youtube.com") TextButton(onClick = { login.launch(SiteLoginActivity.intent(ctx, site, s != null)) }) {
                            Text(if (s == null) "登录" else "重新登录", color = P.accent)
                        }
                        if (s != null) TextButton(onClick = { vm.clearCookies(s) }) { Text("清除", color = P.err) }
                    }
                }
                Spacer(Modifier.height(8.dp))
                Row(verticalAlignment = Alignment.CenterVertically) {
                    OutlinedTextField(other, { other = it }, singleLine = true, shape = RoundedCornerShape(12.dp),
                        placeholder = { Text("其它网址", fontSize = 14.sp) }, modifier = Modifier.weight(1f))
                    TextButton(onClick = {
                        val site = loginSiteFor(other)
                        if (site == null) vm.toast("请填要登录的网站网址，例如 www.example.com")
                        else { other = ""; login.launch(SiteLoginActivity.intent(ctx, site)) }
                    }) { Text("登录", color = P.accent) }
                }
                Text("YouTube 不能在 App 里登录（谷歌不允许），需要的话在电脑浏览器里导出 cookies.txt 再「导入」。",
                    fontSize = 12.sp, color = P.text3, lineHeight = 18.sp, modifier = Modifier.padding(top = 10.dp))
                if (vm.cookieSites.isNotEmpty() && !vm.checkingLogins) Text("重新检查登录有没有效", fontSize = 13.sp, color = P.accent,
                    modifier = Modifier.padding(top = 6.dp).clip(RoundedCornerShape(8.dp)).clickable { vm.checkLogins(force = true) }.padding(vertical = 6.dp))
            }
        },
        confirmButton = { TextButton(onClick = { vm.showCookieManager = false }) { Text("关闭", color = P.text2) } },
        dismissButton = {
            Row {
                TextButton(onClick = { vm.showCookieManager = false; vm.showCookieHelp = true }) { Text("导入说明", color = P.text2) }
                TextButton(onClick = { pick.launch(arrayOf("text/plain", "text/*", "application/octet-stream", "*/*")) }) {
                    Text("导入 cookies.txt", color = P.text2, autoSize = ButtonText, maxLines = 1)      // 字体大时缩小一点，不折成两行
                }
            }
        },
    )
}

@Composable
internal fun CookieHelpDialog(vm: MainViewModel) {
    val pick = rememberLauncherForActivityResult(ActivityResultContracts.OpenDocument()) { uri ->
        uri?.let { vm.showCookieHelp = false; vm.importCookies(it) }
    }
    AlertDialog(
        onDismissRequest = { vm.showCookieHelp = false }, containerColor = P.surface, shape = RoundedCornerShape(22.dp),
        title = { Text("导入网站登录信息", color = P.text, fontSize = 18.sp) },
        text = {
            Column(Modifier.verticalScroll(rememberScrollState())) {
                Text("YouTube 不允许在 App 里登录（有时还会拦截 VPN 节点要求「人机验证」），个别网站在 App 里登录不上。" +
                    "这时可以借电脑浏览器导出登录信息：", fontSize = 14.sp, color = P.text2, lineHeight = 21.sp)
                Spacer(Modifier.height(8.dp))
                listOf(
                    "电脑浏览器（Chrome / Edge / Firefox）安装扩展「Get cookies.txt LOCALLY」",
                    "在浏览器里登录这个网站（YouTube 建议用小号、在无痕窗口里登录），打开网站首页",
                    "点扩展图标 → Export，得到类似 www.tiktok.com_cookies.txt 的文件",
                    "YouTube：导出后关掉无痕窗口（继续用它浏览会让导出的登录信息失效）",
                    "把文件传到手机（微信 / QQ 文件传输都行），点下面的「导入」选中它；从文件管理器分享或打开时，先看哪些网站会被替换，勾选并确认才写入",
                ).forEachIndexed { i, t ->
                    Text("${i + 1}. $t", fontSize = 14.sp, color = P.text2, lineHeight = 21.sp, modifier = Modifier.padding(vertical = 2.dp))
                }
                Spacer(Modifier.height(8.dp))
                Text("登录信息加密保存在本机这个 App 里，每个网站单独保存，可以随时在「网站登录信息」里清除。" +
                    "TikTok、X 等可以直接在「网站登录信息」里点「登录」；B站 在设置页顶部扫码登录。", fontSize = 12.sp, color = P.text3, lineHeight = 18.sp)
            }
        },
        confirmButton = {
            TextButton(onClick = { pick.launch(arrayOf("text/plain", "text/*", "application/octet-stream", "*/*")) }) {
                Text("导入", color = P.accent)
            }
        },
        dismissButton = { TextButton(onClick = { vm.showCookieHelp = false }) { Text("关闭", color = P.text2) } },
    )
}

/** 系统弹窗：允许本 App 在后台不受电池优化限制 */
@android.annotation.SuppressLint("BatteryLife")
private fun requestUnrestricted(ctx: Context, vm: MainViewModel) {
    runCatching {
        ctx.startActivity(Intent(android.provider.Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
            Uri.parse("package:${ctx.packageName}")))
    }.recoverCatching {
        ctx.startActivity(Intent(android.provider.Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
    }.onFailure { vm.toast("请在 设置 → 电池 → 应用耗电管理 里允许本应用后台运行") }
}

/** 设置 → 解析内核：版本、在线更新、自动更新、恢复内置版本 */
@Composable
private fun CoreRows(vm: MainViewModel) {
    val ctx = LocalContext.current
    val info = vm.coreInfo
    val subtitle = vm.coreStatus.ifEmpty { info?.warning.orEmpty() }
    SettingsRow(LineIcons.Refresh, info?.label ?: "yt-dlp 加载中",
        subtitle.ifEmpty { "网站改版导致解析失败时，更新内核通常就能恢复，不用等新的 App" },
        subtitleColor = if (vm.coreStatus.startsWith("更新失败")) P.err else null,
        onClick = if (vm.coreBusy) null else ({ vm.updateCore() })) {
        if (vm.coreBusy) CircularProgressIndicator(progress = { vm.coreProgress }, modifier = Modifier.size(18.dp),
            strokeWidth = 2.dp, color = P.accent)
        else Text("检查更新", fontSize = 13.sp, color = P.accent)
    }
    if (vm.corePending) {
        SettingsRow(null, "重启 App", if (vm.canRestart) (if (info?.downloaded.isNullOrEmpty()) "恢复为内置版本，重启后生效" else "新内核 ${info?.downloaded} 已下载，重启后生效") else "有下载正在进行，下载完再重启",
            onClick = if (vm.canRestart) ({ restartApp(ctx) }) else null) {
            Text("立即重启", fontSize = 13.sp, color = if (vm.canRestart) P.accent else P.text3)
        }
    }
    val canReset = info != null && info.downloaded.isNotEmpty()
    SettingsRow(null, "更新通道", "预览版每天更新，网站改版后修得最快，偶尔会有新问题；一般用稳定版就够了", subtitleIsTip = true) {
        Choice(listOf("stable" to "稳定版", "nightly" to "预览版"), vm.coreChannel) { vm.changeCoreChannel(it) }
    }
    SettingsRow(null, "自动更新内核", "连着 Wi-Fi 时每天检查一次；有新版就自动下载，下次打开 App 时用上。" +
            "解析失败、看起来像是内核过期时也会马上检查一次", subtitleIsTip = true, divider = canReset) {
        Switch(vm.autoCoreUpdate, { vm.changeAutoCoreUpdate(it) })
    }
    if (canReset) {
        SettingsRow(null, "恢复为内置版本", "更新后反而解析不了时用，回到 App 自带的 ${info?.bundled}", subtitleIsTip = true, divider = false,
            onClick = { vm.resetCore() }) {
            Text("恢复", fontSize = 13.sp, color = P.text2)
        }
    }
}

/** 重新打开 App（新内核要重启 Python 才能生效） */
fun restartApp(ctx: Context) {
    // 在前台直接启动新的任务再结束进程：系统发现界面所在的进程没了，会新开一个进程把它打开
    // （安卓 14 起不允许用定时器从后台拉起界面）
    val component = ctx.packageManager.getLaunchIntentForPackage(ctx.packageName)?.component ?: return
    ctx.startActivity(Intent.makeRestartActivityTask(component))
    Runtime.getRuntime().exit(0)
}

/** 更新内容里的一行：支持 **粗体** 和 `行内代码` */
@Composable
internal fun richText(text: String): androidx.compose.ui.text.AnnotatedString = androidx.compose.ui.text.buildAnnotatedString {
    val rx = Regex("""\*\*(.+?)\*\*|`([^`]+)`""")
    var pos = 0
    for (m in rx.findAll(text)) {
        append(text.substring(pos, m.range.first))
        if (m.groupValues[1].isNotEmpty()) {
            pushStyle(androidx.compose.ui.text.SpanStyle(fontWeight = FontWeight.SemiBold, color = P.text))
            append(m.groupValues[1])
        } else {
            pushStyle(androidx.compose.ui.text.SpanStyle(fontFamily = androidx.compose.ui.text.font.FontFamily.Monospace,
                background = P.subtle, fontSize = 13.sp))
            append(m.groupValues[2])
        }
        pop()
        pos = m.range.last + 1
    }
    append(text.substring(pos))
}

@Composable
internal fun BatteryDialog(vm: MainViewModel) {
    val ctx = LocalContext.current
    VdAlert(title = "让后台下载不被限速？",
        text = "很多手机锁屏后会限制后台 App 的网速，下载会变得很慢。\n\n点「去开启」，在弹出的窗口里选「允许」即可。之后也可以在「设置」里开启。",
        confirm = "去开启", dismiss = "以后再说", onConfirm = { vm.askBattery = false; requestUnrestricted(ctx, vm) },
        onDismiss = { vm.askBattery = false })
}

@Composable
internal fun CoverDialog(item: VideoItem, vm: MainViewModel) {
    Dialog(onDismissRequest = { vm.coverItem = null }) {
        Surface(shape = RoundedCornerShape(22.dp), color = P.surface) {
            Column(Modifier.padding(16.dp)) {
                Text(item.title, maxLines = 2, overflow = TextOverflow.Ellipsis, fontWeight = FontWeight.SemiBold, color = P.text, fontSize = 15.sp)
                Spacer(Modifier.height(12.dp))
                AsyncImage(item.thumbnail, "封面", contentScale = ContentScale.Fit,
                    modifier = Modifier.fillMaxWidth().heightIn(max = 420.dp).clip(RoundedCornerShape(12.dp)))
                Row(Modifier.padding(top = 12.dp), verticalAlignment = Alignment.CenterVertically) {
                    Text("保存原图到相册（JPG）", fontSize = 12.sp, color = P.text3, modifier = Modifier.weight(1f))
                    TextButton(onClick = { vm.coverItem = null }) { Text("关闭", color = P.text2) }
                    PrimaryButton("保存封面", icon = LineIcons.Download) { vm.saveCoverNow(item); vm.coverItem = null }
                }
            }
        }
    }
}

@Composable
internal fun DuplicateDialog(item: VideoItem, hit: HistoryHit, vm: MainViewModel) {
    val ctx = LocalContext.current
    AlertDialog(
        onDismissRequest = { vm.duplicate = null }, containerColor = P.surface, shape = RoundedCornerShape(22.dp),
        title = { Text("已经下载过了", color = P.text, fontSize = 18.sp) },
        text = { Text("「${item.title}」的「${hit.quality}」在 ${fmtTime(hit.ts)} 下载过，还要再下载一次吗？", color = P.text2, fontSize = 14.sp) },
        confirmButton = {
            TextButton(onClick = {
                vm.duplicate = null
                vm.toast(if (vm.startDownload(item)) "✓ 已加入下载" else "未重复添加，请查看下载列表")
            }) { Text("重新下载", color = P.accent) }
        },
        dismissButton = {
            Row {
                TextButton(onClick = { vm.duplicate = null }) { Text("取消", color = P.text2) }
                TextButton(onClick = { vm.duplicate = null; openSaved(ctx, hit.uri, vm) }) { Text("打开已有文件", color = P.text) }
            }
        },
    )
}

@Composable
internal fun ConfirmSharedLogin(model: LoginModel, request: SharedLogin) {
    var chosen by remember(request) { mutableStateOf(emptySet<String>()) }
    val cancel = { model.finishShare(request, emptySet()) }
    AlertDialog(
        onDismissRequest = cancel, containerColor = P.surface,
        title = { Text("导入外部登录信息？", color = P.text) },
        text = {
            Column(Modifier.verticalScroll(rememberScrollState())) {
                Text("只勾选自己导出的可信网站。替换后会改用文件里的账号。", color = P.text2)
                request.rows.forEach { row ->
                    val key = row.getString("site")
                    val checked = key in chosen
                    Row(Modifier.fillMaxWidth().clickable { chosen = if (checked) chosen - key else chosen + key }
                        .padding(vertical = 8.dp), verticalAlignment = Alignment.CenterVertically) {
                        Checkbox(checked, onCheckedChange = null)
                        Text(row.getString("name") + if (row.getBoolean("replace")) "（替换已有）" else "（新增）",
                            modifier = Modifier.padding(start = 8.dp), color = P.text)
                    }
                }
            }
        },
        dismissButton = { TextButton(onClick = cancel) { Text("取消") } },
        confirmButton = {
            TextButton(enabled = chosen.isNotEmpty(), onClick = { model.finishShare(request, chosen) }) {
                Text("确认导入（${chosen.size}）")
            }
        }
    )
}
