package com.videodl.app

import android.content.res.Configuration
import android.os.Build
import android.view.ViewTreeObserver
import android.view.WindowInsets
import android.view.WindowManager
import androidx.activity.compose.LocalActivity
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.interaction.collectIsFocusedAsState
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.SideEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.platform.LocalConfiguration
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.text.TextRange
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.TextFieldValue
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.window.DialogWindowProvider

/** 时、分、秒三格，用数字键盘就能填（手机输入法里打冒号要切好几次键盘） */
private class ClipTime(sec: Int, long: Boolean) {
    val parts = List(3) { i ->
        val v = when (i) { 0 -> sec / 3600; 1 -> if (long) sec / 60 % 60 else sec / 60; else -> sec % 60 }
        mutableStateOf(TextFieldValue("%02d".format(v)))
    }
    val focus = List(3) { FocusRequester() }
    val seconds get() = parts.fold(0) { acc, p -> acc * 60 + (p.value.text.toIntOrNull() ?: 0) }
}

/** 「只下一段」：填开始、结束时间 */
@Composable
internal fun ClipDialog(item: VideoItem, vm: MainViewModel) {
    val total = item.duration
    val long = total >= 3600 || total <= 0                  // 超过一小时（或不知道多长）才显示「时」那一格
    val from = remember(item) { ClipTime(item.clip?.first?.toInt() ?: 0, long) }
    val to = remember(item) { ClipTime(item.clip?.second?.toInt() ?: total.toInt(), long) }
    val a = from.seconds
    val b = to.seconds
    val error = when {
        b - a < 1 -> "结束时间要比开始时间晚至少 1 秒"
        total > 0 && b > total + 1 -> "结束时间超过了视频总长 ${Clip.clock(total)}"
        else -> ""
    }
    AlertDialog(onDismissRequest = { vm.clipItem = null }, containerColor = P.surface, shape = RoundedCornerShape(22.dp),
        title = { Text("只下载其中一段", color = P.text, fontSize = 18.sp) },
        text = {
            FitAboveKeyboard()
            Column(Modifier.verticalScroll(rememberScrollState())) {
                if (total > 0) Text("视频总长 ${Clip.clock(total)}，填开始和结束的时间：", color = P.text2, fontSize = 14.sp, lineHeight = 20.sp)
                Spacer(Modifier.height(12.dp))
                TimeRow("开始", from, long, next = to.focus[if (long) 0 else 1])
                Spacer(Modifier.height(10.dp))
                TimeRow("结束", to, long, next = null)
                Spacer(Modifier.height(12.dp))
                Text(error.ifEmpty { "将下载 ${Clip.clock(a.toDouble())} ～ ${Clip.clock(b.toDouble())}，共 ${Clip.clock((b - a).toDouble())}" },
                    color = if (error.isEmpty()) P.text else P.err, fontSize = 14.sp, lineHeight = 20.sp)
                Text("清晰度：${item.options.getOrNull(item.selected)?.tag ?: ""}（在卡片上改）", color = P.text3, fontSize = 13.sp,
                    lineHeight = 19.sp, modifier = Modifier.padding(top = 4.dp))
                Text("只下载这一段，不用下完整个视频。画质不变，开头会从最近的一个关键帧开始，可能比填的时间早几秒。", color = P.text3,
                    fontSize = 13.sp, lineHeight = 19.sp, modifier = Modifier.padding(top = 6.dp))
            }
        },
        confirmButton = {
            TextButton(enabled = error.isEmpty(), onClick = { vm.clipItem = null; vm.downloadClip(item, a.toDouble(), b.toDouble()) }) {
                Text("下载这一段", color = if (error.isEmpty()) P.accent else P.text4)
            }
        },
        dismissButton = { TextButton(onClick = { vm.clipItem = null }) { Text("取消", color = P.text2) } })
}

/** 横屏悬浮输入法不占底边，系统也不提供浮窗坐标。给常见的右侧布局留空间。 */
internal fun keyboardOffset(width: Int, dialog: Int, left: Int, landscape: Boolean, visible: Boolean, bottom: Int): Int {
    if (!landscape || !visible || bottom != 0 || dialog <= 0 || dialog >= width) return 0
    val room = ((width - dialog) / 2 - left).coerceAtLeast(0)
    return -minOf(width / 5, room)
}

/** 保留普通键盘的纵向避让。横屏高度很小时不再压缩输入区。 */
@Suppress("DEPRECATION")
@Composable
internal fun FitAboveKeyboard() {
    val window = (LocalView.current.parent as? DialogWindowProvider)?.window ?: return
    val config = LocalConfiguration.current
    val tall = config.screenHeightDp >= 480
    SideEffect {
        window.setSoftInputMode(if (tall) WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE else WindowManager.LayoutParams.SOFT_INPUT_ADJUST_UNSPECIFIED)
    }
    if (Build.VERSION.SDK_INT < 30 || config.orientation != Configuration.ORIENTATION_LANDSCAPE) return
    val host = LocalActivity.current?.window?.decorView ?: return
    DisposableEffect(window, host) {
        val dialog = window.decorView
        val original = window.attributes.x
        val gap = (16 * host.resources.displayMetrics.density).toInt()
        val ime = WindowInsets.Type.ime()
        val safe = WindowInsets.Type.systemBars() or WindowInsets.Type.displayCutout()
        // 悬浮键盘出现和收起时窗口尺寸可能不变。只在位置变化时才通知系统重新布局。
        val listener = ViewTreeObserver.OnPreDrawListener {
            val outer = host.rootWindowInsets
            val inner = dialog.rootWindowInsets
            val visible = inner?.isVisible(ime) == true || outer?.isVisible(ime) == true
            val bottom = maxOf(inner?.getInsets(ime)?.bottom ?: 0, outer?.getInsets(ime)?.bottom ?: 0)
            val left = (outer?.getInsets(safe)?.left ?: 0) + gap
            val x = original + keyboardOffset(host.width, dialog.width, left, host.width > host.height, visible, bottom)
            if (window.attributes.x != x) window.attributes = window.attributes.apply { this.x = x }
            true
        }
        val observer = dialog.viewTreeObserver
        observer.addOnPreDrawListener(listener)
        onDispose {
            val current = if (observer.isAlive) observer else dialog.viewTreeObserver
            if (current.isAlive) current.removeOnPreDrawListener(listener)
            if (window.attributes.x != original) window.attributes = window.attributes.apply { x = original }
        }
    }
}

@Composable
private fun TimeRow(title: String, t: ClipTime, long: Boolean, next: FocusRequester?) {
    Row(verticalAlignment = Alignment.CenterVertically) {
        Text(title, color = P.text2, fontSize = 14.sp)
        Spacer(Modifier.width(10.dp))
        val units = listOf("时", "分", "秒")
        for (i in (if (long) 0 else 1)..2) {
            NumBox(t.parts[i].value, { t.parts[i].value = it }, t.focus[i], next = if (i < 2) t.focus[i + 1] else next)
            Text(units[i], color = P.text3, fontSize = 14.sp, modifier = Modifier.padding(horizontal = 6.dp))
        }
    }
}

@Composable
private fun NumBox(value: TextFieldValue, onChange: (TextFieldValue) -> Unit, me: FocusRequester, next: FocusRequester?) {
    val focus = LocalFocusManager.current
    val source = remember { MutableInteractionSource() }
    val focused by source.collectIsFocusedAsState()
    // 点进去时全选：直接打数字就换掉原来的
    LaunchedEffect(focused) { if (focused) onChange(value.copy(selection = TextRange(0, value.text.length))) }
    Box(Modifier.width(52.dp).clip(RoundedCornerShape(10.dp)).background(P.bg)
        .border(1.dp, if (focused) P.accent else P.borderStrong, RoundedCornerShape(10.dp)).padding(vertical = 9.dp),
        contentAlignment = Alignment.Center) {
        BasicTextField(value, { v ->
            val digits = v.text.filter { it.isDigit() }.take(2)
            val filled = digits.length == 2 && value.text.length < 2
            onChange(if (digits == v.text) v else v.copy(text = digits, selection = TextRange(digits.length)))
            if (filled) next?.requestFocus()            // 填满两位自动跳到下一格
        }, singleLine = true, textStyle = TextStyle(fontFamily = Sans, fontSize = 16.sp, color = P.text, textAlign = TextAlign.Center),
            cursorBrush = SolidColor(P.accent),
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number, imeAction = if (next == null) ImeAction.Done else ImeAction.Next),
            keyboardActions = KeyboardActions(onNext = { next?.requestFocus() }, onDone = { focus.clearFocus() }),
            interactionSource = source, modifier = Modifier.width(44.dp).focusRequester(me))
    }
}
