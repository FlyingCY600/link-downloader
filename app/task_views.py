"""下载页和结果卡片共用的进度行与任务提示。"""
import os
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget
from . import core, ffprog, icons, theme, logsafe, ui
from .cloud_ui import task_cloud_text
from .theme import c
from .ui import Card, HLine, IconButton, PlatformTag, ProgressLine
from .widgets import CoverView, ElidedLabel, ShrinkLabel, cover_url
from .fmt import fmt_duration, fmt_speed
from .ui_kit import reveal_in_explorer, label, restyle
from .result_card import will_burn


PROGRESS_STATE = {core.DONE: 'done', core.EXISTS: 'done', core.FAILED: 'failed', core.PAUSED: 'paused',
                  core.CANCELED: 'paused', core.MERGING: 'merging'}


class TaskView(Card):
    """一个下载任务。compact=True：嵌在解析结果卡片里的进度条；否则是「下载」页里的一张卡片。"""

    def __init__(self, win, task, compact):
        super().__init__(radius=14, fill=None if compact else 'surface', border=None if compact else 'border')
        self.win, self.task, self.compact = win, task, compact
        self.state = None
        self._seen = {}             # 上次显示的内容：没变的部分刷新时不碰
        self.b1 = IconButton('pause', '暂停', size=30, icon_size=17)
        self.b2 = IconButton('x', '取消', size=30, icon_size=17)
        self.b3 = IconButton('folder', '打开所在文件夹', size=30, icon_size=17)
        self.b1.clicked.connect(lambda: win._task_primary(self.task))
        self.b2.clicked.connect(lambda: win._task_secondary(self.task))
        self.b3.clicked.connect(lambda: reveal_in_explorer(self.task.filepath or self.task._expected_name
                                                           or self.task.out_dir))
        self.bar = ProgressLine(height=5 if compact else 6)
        self.status = label('', 'metaStrong')
        self.detail = ElidedLabel('', 'meta')
        self.note = label('', 'st_warn', wrap=True)         # 下完以后的说明，单独一行、完整显示
        self.note.hide()
        self.hint = None                                    # 第一次下到弹幕版、字幕时的说明（见 TaskHint）
        self.name = None
        self.cover = None
        btns = QHBoxLayout()
        btns.setSpacing(2)
        for b in (self.b1, self.b2, self.b3):
            btns.addWidget(b)
        if compact:
            v = QVBoxLayout(self)
            v.setContentsMargins(0, 0, 0, 0)
            v.setSpacing(6)
            v.addWidget(HLine())
            top = QHBoxLayout()
            top.setSpacing(8)
            icon = QLabel()
            icon.setPixmap(icons.pixmap('download', c('text3'), 15))
            self._icon = icon
            self.tag = ShrinkLabel(self._tag_text(), 'metaStrong')
            top.addWidget(icon)
            top.addWidget(self.tag)
            top.addWidget(self.status)
            top.addWidget(self.detail, 1)
            top.addLayout(btns)
            self._line = top
            v.addLayout(top)
            v.addWidget(self.bar)
            v.addWidget(self.note)
            self._col = v
        else:
            h = QHBoxLayout(self)
            h.setContentsMargins(12, 12, 12, 12)
            h.setSpacing(14)
            url = cover_url(task.video.info)
            self.cover = CoverView(112, 63, radius=8)
            self.cover.set_placeholder(task.video.platform)
            self.cover_url = url
            if win.thumbs.get(url):
                self.cover.set_pixmap(win.thumbs.get(url))
            elif url:
                win.thumbs.request(url, task.video.info.get('webpage_url') or task.video.url)
            h.addWidget(self.cover, 0, Qt.AlignTop)
            col = QVBoxLayout()
            col.setSpacing(6)
            self.name = ElidedLabel(task.video.title, 'cardTitle')
            col.addWidget(self.name)
            line = QHBoxLayout()
            line.setSpacing(8)
            line.addWidget(PlatformTag(task.video.platform))
            self.tag = ElidedLabel(self._tag_text(), 'meta')
            line.addWidget(self.tag, 1)
            col.addLayout(line)
            col.addWidget(self.bar)
            bottom = QHBoxLayout()
            bottom.setSpacing(8)
            bottom.addWidget(self.status)
            bottom.addWidget(self.detail, 1)
            self._line = bottom
            col.addLayout(bottom)
            col.addWidget(self.note)
            self._col = col
            h.addLayout(col, 1)
            h.addLayout(btns)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(lambda pos: win._task_menu(self.task, self.mapToGlobal(pos)))
        self.refresh()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if self.compact:        # 「高码率 · 片段 1h01m00s-1h02m10s · 弹幕版」这样很长的名字：最多占四成多一点，给进度、速度留位置
            self.tag.setMaximumWidth(max(120, int(self.width() * 0.42)))

    def _tag_text(self):
        task = self.task
        s = self.win.settings
        extras = ['封面'] if task.save_cover else []
        if task.save_danmaku and s.save_danmaku and core.has_danmaku(task.video.info):
            extras.append('弹幕版' if self._will_burn() else '弹幕')
        if task.save_subs and s.save_subs and any(core.pick_subtitles(task.video.info, s.sub_langs)):
            extras.append('字幕')
        pick = f' · {len(task.pick)}/{len(task.video.info.get("vd_gallery") or [])} 张' if task.pick else ''   # 图文只选了几张
        return task.tag.replace('] [', ' · ') + pick + ''.join(f' + {x}' for x in extras)

    def _will_burn(self):
        """下完以后会不会生成弹幕版"""
        return self.task.save_danmaku and will_burn(self.win.settings, self.task.video.info, self.task.option)

    def mouseDoubleClickEvent(self, e):
        if self.task.status in (core.DONE, core.EXISTS):
            self.win._open_file(self.task)

    def refresh(self, force=False):
        """按任务当前的状态更新显示。下载时每个任务每秒要刷新好几次，所以只改真正变了的部分：
        文字、图标、提示没变就不重设；状态颜色用样式类（st_ok、st_err…），只在状态变化时换一次，
        不在每次进度更新时调用 setStyleSheet（那会触发样式重新计算，十来个任务同时下载时界面明显发涩）。
        force：换主题后全部重设一遍。"""
        task = self.task
        s = task.status
        seen = self._seen

        def changed(key, value):
            if force or seen.get(key, seen) != value:
                seen[key] = value
                return True
            return False

        if self.name is not None and task.filepath and changed('path', task.filepath):
            self.name.set_full_text(os.path.basename(task.filepath), task.filepath)
        if self.compact and force:
            self._icon.setPixmap(icons.pixmap('download', c('text3'), 15))
        state = PROGRESS_STATE.get(s, 'running')
        role = {'done': 'ok', 'failed': 'err', 'paused': 'text4', 'merging': 'info'}.get(state, 'brand')
        # 片段刚开始时 ffmpeg 还在找位置，没有进度：进度条来回走，不显示不动的 0%。录直播没有总长度，一直来回走
        clip_wait = s == core.RUNNING and bool(task.section) and not task.downloaded
        rec = s == core.RUNNING and task.live
        saving = rec and bool(task._stop or task.stage)         # 点了「结束录制」，正在收尾
        post = task.post if s == core.MERGING else None         # 合并、转换干到哪了：知道了进度条就照着走
        self.bar.set_state(post or task.progress, role, indeterminate=(s == core.MERGING and not post or clip_wait or rec))

        parts = []
        if clip_wait:
            if task.total:
                parts.append(f'预计约 {core.fmt_size(task.total)}')
        elif task.total:
            parts.append(f'{core.fmt_size(task.downloaded) if task.downloaded else "0 MB"} / {core.fmt_size(task.total)}'
                         if s in (core.RUNNING, core.PAUSED) and task.downloaded < task.total
                         else core.fmt_size(task.total))
        elif task.downloaded:
            parts.append(core.fmt_size(task.downloaded))
        if s == core.DONE and task.recorded:
            parts.append(f'录了 {fmt_duration(task.recorded)}')
        if s in (core.DONE, core.EXISTS) and task.extras:
            subs = [core.sub_name(x) for x in task.extras if x not in ('danmaku', 'burned')]
            burned = 'burned' in task.extras
            only = burned and task.filepath == task.burned_path         # 只留了弹幕版：单独的弹幕文件也删了
            bits = (['字幕 ' + '/'.join(subs) + ('（在视频里）' if task.subs_embedded else '')] if subs else []) \
                + (['弹幕'] if 'danmaku' in task.extras and not only else []) \
                + (['弹幕版视频'] if burned else [])
            parts.append('已存 ' + ' + '.join(bits))
        note = task.note if s == core.DONE else ''      # 「服务器上缺了 2 小段视频（约 4 秒），已跳过」
        if changed('note', note):
            self.note.setText(note)
            self.note.setVisible(bool(note))
        hint = task.hint if s in (core.DONE, core.EXISTS) else ''
        if changed('hint', hint):
            if self.hint is not None:
                self.hint.deleteLater()
                self.hint = None
            if hint:
                self.hint = TaskHint(self.win, task)
                self._col.addWidget(self.hint)
        if s == core.RUNNING:
            if task.speed:
                parts.append(fmt_speed(task.speed))
            if task.eta:
                parts.append(f'剩余 {fmt_duration(task.eta)}')
        cloud_text, _ = task_cloud_text(self.win, task)
        if cloud_text:
            parts.append(cloud_text)
        detail = '  ·  '.join(parts)
        # 有用户奇怪：下载时显示的和最后的文件不一样大。放不下就不显示：先保证看得到速度和剩余时间
        more = '  ·  弹幕版通常比这大' if detail and s in (core.RUNNING, core.PAUSED, core.MERGING) and self._will_burn() else ''
        raw = logsafe.redact(task.error_raw)
        if changed('detail', (detail, more, raw)):
            self.detail.set_full_text(detail, raw or None, more)

        status = core.STATUS_TEXT.get(s, s)
        if clip_wait:
            status = '正在下载片段…'
        elif rec:
            status = '正在保存…' if saving else f'正在录制 {fmt_duration(task.recorded)}' if task.recorded else '正在连接直播…'
        elif s == core.RUNNING:
            stage = '正在停下来…' if task._stop else task.retry or task.stage
            status = f'{task.progress * 100:.0f}%' + (f' · {stage}' if stage else '')
        elif s == core.MERGING and task.stage:
            status = task.stage + (ffprog.post_text(post, task.post_eta) or '…')
        if s == core.FAILED and task.error:
            status = f'失败：{logsafe.redact(task.error)}'
            if task.recovery and task.filepath:
                status += '（右键打开所在文件夹查看原文件，重试只继续处理）'
            elif task.downloaded and task.files.dump()['files']:
                status += '（保留了临时文件，重试时核对续传）'
        if changed('status', status):
            self.status.setText(status)
        tip = task.error_raw or task.error or status
        if s == core.FAILED and task.error and task.error_raw and task.error not in task.error_raw:
            tip = f'{task.error}\n\n{task.error_raw}'
        if changed('tip', tip):
            self.status.setToolTip(ui.plain_tip(logsafe.redact(tip)))
        if changed('role', theme.STATUS_ROLE.get(s, 'text2')):
            restyle(self.status, 'st_' + seen['role'])
        # 失败时原因占满整行、放不下就换行（以前切在 460 像素，长一点的提示看不到后半句）；文件大小这时没有用，不显示
        failed = s == core.FAILED and bool(task.error)
        if changed('wide', failed):
            self.status.setWordWrap(failed)
            self.detail.setVisible(not failed)
            self._line.setStretchFactor(self.status, 1 if failed else 0)

        done = s in (core.DONE, core.EXISTS)
        b1 = {core.QUEUED: ('pause', '暂停'), core.RUNNING: ('pause', '暂停'), core.PAUSED: ('play', '继续'),
              core.FAILED: ('refresh', '重试'), core.CANCELED: ('refresh', '重试'),
              core.DONE: ('play_circle', '打开文件'), core.EXISTS: ('play_circle', '打开文件')}.get(s, ('pause', '暂停'))
        if rec:
            b1 = ('stop', '结束录制（录到的存成 MP4）')
        elif task.live and s in (core.PAUSED, core.FAILED, core.CANCELED):
            b1 = ('record', '开始录' if s == core.PAUSED else '重新录')
        if changed('b1', (b1, done)):
            self.b1.color_role = 'ok' if done else 'err' if rec else None
            self.b1.set_icon(*b1)
        if changed('b1_on', s != core.MERGING and not saving):
            self.b1.setEnabled(s != core.MERGING and not saving)
        finished = s in (core.DONE, core.EXISTS, core.CANCELED, core.FAILED)
        if changed('b2', (finished, rec)):
            self.b2.set_icon('trash' if finished else 'x',
                             '从列表移除' if finished else '不要了（已经录到的会删掉）' if rec else '取消')
        b2_on = s != core.MERGING or task.stage.startswith('弹幕版') or task.stage == '提取音轨'
        if changed('b2_on', b2_on):
            self.b2.setEnabled(b2_on)


class TaskHint(QWidget):
    """第一次下到弹幕版、第一次下到字幕时，在这个任务下面说明一下。各只出现一次（有用户不知道怎么回事，但每次都提醒又烦人）。"""
    # task.hint → (说明, [(按钮, 改哪个设置, 改成什么, 改完说什么)])；改哪个设置是空的：只关掉这条说明
    KINDS = {
        'burned': ('下到的是弹幕版：弹幕已经画进视频里了，没有另外留原视频。不想要弹幕的话，可以在这里改：', [
            ('以后只要原视频', 'save_danmaku', False,
             '以后下 B站 视频不带弹幕（输入框下面的「弹幕」关掉了）。刚才这个视频：再点一次「下载」，就是没有弹幕的'),
            ('以后两个都留', 'keep_original', True, '以后原视频和弹幕版都会留下（设置 → 字幕与弹幕 里可以改）'),
            ('就要弹幕版', '', None, '')]),
        'subs': ('字幕存成了和视频同名的 .srt 文件，放在一起：用 PotPlayer、VLC、MPC-HC 打开视频会自动显示。'
                 'Windows 自带的播放器要在字幕菜单里手动选这个文件。', [
                     ('以后把字幕放进视频文件里', 'embed_subs', True,
                      '以后下载的字幕会放进视频文件里，在播放器的字幕菜单里开关（设置 → 字幕与弹幕 里可以改）'),
                     ('知道了，不再提示', '', None, '')]),
    }

    def __init__(self, win, task):
        super().__init__()
        self.win, self.task = win, task
        text, buttons = self.KINDS[task.hint]
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(4)
        v.addWidget(label(text, 'metaStrong', wrap=True))
        row = QHBoxLayout()
        row.setSpacing(14)
        self.buttons = []
        for text, key, value, said in buttons:
            b = QPushButton(text)
            b.setObjectName('link')
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, k=key, x=value, t=said: self._pick(k, x, t))
            self.buttons.append(b)
            row.addWidget(b)
        row.addStretch(1)
        v.addLayout(row)

    def _pick(self, key, value, said):
        if key:
            setattr(self.win.settings, key, value)
            self.win.setting_changed(key)
            self.win.notify(said, 'ok')
        self.task.hint = ''
        self.win._on_task_updated(self.task)
