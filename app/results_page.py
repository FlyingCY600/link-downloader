"""解析输入、排队、选集、结果卡片、封面、清晰度与下载操作。"""
import datetime
from dataclasses import replace
import os
import threading
import shiboken6
from PySide6.QtCore import QPoint, Qt, QTimer, QUrl
from PySide6.QtGui import QActionGroup, QDesktopServices, QGuiApplication
from PySide6.QtWidgets import QFileDialog, QHBoxLayout, QLabel, QSizePolicy, QStackedWidget, QVBoxLayout
from . import collection, comments, logsafe, explain, bilibili, core, greetings, icons, pan, ui
from .core import direct_media
from .episode_dialog import EpisodeDialog
from .history import VIDEO, video_key
from .section_dialog import SectionDialog
from .theme import c
from .titlebar import CAPTION_W, TITLE_H
from .tg_ui import is_tg_url
from .ui import Card, Chip, Combo, Composer, IconButton, PlatformTag, SelectButton, Spark
from .widgets import CoverDialog, CoverView, ElidedLabel, save_cover_bytes
from .fmt import fmt_duration, fmt_ago
from .ui_kit import COLUMN, set_btn_icon, button, label, restyle, clear_widget, centered, scroll_area
from .result_card import will_burn, danmaku_tag, danmaku_chip_tip, ResultRow, ResultCard


# 输入框下方的清晰度预设：(键, 名称, 取值, 说明)
PRESETS = [('pick', '逐个选择', None, '每个视频默认最高画质，可在卡片里单独改'),
           ('best', '全部最高画质', 'best', ''), ('1080', '全部 1080p', 1080, '没有时取更低一档'),
           ('720', '全部 720p', 720, ''), ('480', '全部 480p', 480, ''), ('360', '全部 360p', 360, ''),
           ('audio', '全部仅音频', 'audio', '只列出音频：无损、杜比全景声、Opus、AAC…，默认选音质最好的'),
           ('mp3', '全部转为 MP3', 'mp3', '只列出音频，默认选转为 MP3')]
AUDIO_PRESETS = ('audio', 'mp3')
PRESET_BY_KEY = {k: (name, val, tip) for k, name, val, tip in PRESETS}


class ResultsPage:
    def _new_parse(self):
        """像 Claude 的「新建」：回到首页（问候语 + 居中输入框）。
        之前的解析结果先留着（首页有「回到刚才的解析结果」），在首页解析新链接时才清掉；下载不受影响。"""
        if (self.rows or self.pan_cards or self.tg_cards or self.sniff_card is not None or self._ss.auto_cards) and not self.fresh:  # [stream-sniffer]
            self.fresh = True
            self._update_parse_mode()
        self._go('parse')
        self.composer.edit.setFocus()

    def _back_to_results(self):
        self.fresh = False
        self._update_parse_mode()
        self._go('parse')

    ago = staticmethod(fmt_ago)

    # 解析页 ----------------------------------------------------------
    def _build_parse_page(self):
        page = clear_widget('page')
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)

        # 顶栏（有结果时显示）：就是窗口的标题栏那一行，和右上角的最小化 / 最大化 / 关闭按钮并排，
        # 右边让开窗口按钮再空 20px，两组按钮不会挨在一起点错（以前「全部下载」压在最小化按钮下面）。
        # 空白处照样可以拖动窗口、双击最大化（titlebar.py 只把按钮之类的控件当成可以点的）
        head = clear_widget()
        head.setFixedHeight(TITLE_H)
        hh = QHBoxLayout(head)
        hh.setContentsMargins(24, 0, CAPTION_W + 20, 0)
        hh.setSpacing(8)
        hh.addWidget(label('解析结果', 'headTitle'))
        hh.addSpacing(2)
        self.res_label = ElidedLabel('', 'meta')      # 窗口窄时「12 / 30 个视频 · 正在解析 3 个」显示省略号，不把窗口撑宽
        hh.addWidget(self.res_label, 1)
        self.parse_status = label('', 'meta')
        hh.addWidget(self.parse_status)
        hh.addSpacing(4)
        self.retry_btn = button('', self._retry_failed, tip='没解析成功的链接全部重新解析一遍（比如忘了开代理、断网、被网站限制）', icon='refresh')
        self.retry_btn.setProperty('compact', True)
        self.retry_btn.setFixedHeight(30)
        self.retry_btn.hide()           # 失败两个以上才出现（见 _do_update_res_label）
        hh.addWidget(self.retry_btn)
        clear_btn = IconButton('trash', '清空解析结果', size=30, icon_size=17)
        clear_btn.clicked.connect(self._clear_results)
        hh.addWidget(clear_btn)
        all_btn = button('全部下载', self._download_all, 'primary', '按每张卡片的选择全部下载（视频按选好的清晰度，网盘按勾选的文件）', 'download')
        all_btn.setProperty('compact', True)      # 标题栏只有 36px 高：用矮一点的按钮
        all_btn.setFixedHeight(30)
        hh.addWidget(all_btn)
        self.parse_head = head
        v.addWidget(head)

        self.parse_stack = QStackedWidget()
        v.addWidget(self.parse_stack, 1)

        # 空状态：星芒 + 衬线问候语 + 居中的输入框
        empty = clear_widget('page')
        ev = QVBoxLayout(empty)
        ev.setContentsMargins(24, 0, 24, 0)
        ev.setSpacing(0)
        ev.addStretch(10)
        hero = clear_widget()
        hv = QVBoxLayout(hero)
        hv.setContentsMargins(0, 0, 0, 0)
        hv.setSpacing(0)
        greet = QHBoxLayout()
        greet.setSpacing(16)
        greet.addStretch(1)
        self.hero_spark = Spark(42)
        greet.addWidget(self.hero_spark)
        self.greeting = label('', 'greeting')
        self._new_greeting()
        greet.addWidget(self.greeting)
        greet.addStretch(1)
        hv.addLayout(greet)
        hv.addSpacing(24)
        self.hero_slot = QVBoxLayout()
        self.hero_slot.setSpacing(0)
        hv.addLayout(self.hero_slot)
        hv.addSpacing(10)
        chips = QHBoxLayout()
        chips.setSpacing(8)
        chips.addStretch(1)
        self.back_chip = Chip('回到刚才的解析结果', 'list', height=34,
                              tip='点了「解析新链接」后，之前的解析结果还留着；在这里解析新链接时才会清掉')
        self.back_chip.clicked.connect(self._back_to_results)
        self.back_chip.hide()
        chips.addWidget(self.back_chip)
        for text, icon, slot, tip in (
                ('粘贴并解析', 'clipboard', self._paste_and_parse, '解析剪贴板里的链接'),
                ('打开下载文件夹', 'folder', self._open_dir, ''),
                ('B站扫码登录', 'tv', self._bili_clicked, '登录后解锁 1080P 高码率 / 4K 等大会员画质'),
                ('历史记录', 'clock', lambda: self._go('history'), '')):
            chip = Chip(text, icon, tip=tip, height=34)
            chip.clicked.connect(slot)
            chips.addWidget(chip)
            if icon == 'tv':
                self.bili_chip = chip
        chips.addStretch(1)
        hv.addLayout(chips)
        ev.addWidget(centered(hero, 720, (0, 0, 0, 0)))
        ev.addStretch(13)
        self.parse_stack.addWidget(empty)

        # 有结果时：卡片列表（最新的在最上面）+ 底部输入框
        res = clear_widget('page')
        rv = QVBoxLayout(res)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.setSpacing(0)
        col = clear_widget()
        self.res_list = QVBoxLayout(col)
        self.res_list.setContentsMargins(0, 6, 0, 18)
        self.res_list.setSpacing(12)
        self.res_list.addStretch(1)
        # 滚动区两边各留出滚动条的 10px（fluent_center），里面的边距相应减 10：卡片和下面的输入框左右对齐
        lane = ui.SCROLL_LANE
        self.res_scroll = scroll_area(centered(col, COLUMN, (24 - lane, 0, 24 - lane, 0)), bar='fluent_center')
        rv.addWidget(self.res_scroll, 1)
        dock = clear_widget()
        self.dock_slot = QVBoxLayout(dock)
        self.dock_slot.setContentsMargins(0, 0, 0, 10)
        rv.addWidget(centered(dock, COLUMN + 20, (14, 0, 14, 0)))
        self.parse_stack.addWidget(res)

        # 输入框（只有一个，在两种状态之间移动）
        box = clear_widget()
        bv = QVBoxLayout(box)
        bv.setContentsMargins(0, 0, 0, 0)
        bv.setSpacing(4)
        self.clip_bar = self._build_clip_bar()
        bv.addWidget(self.clip_bar)
        self.composer = Composer('粘贴视频、网盘、磁力或 Telegram 链接…')
        self.composer.submitted.connect(self._parse_input)
        self.composer.plus.setToolTip('粘贴、从文件导入链接、识别二维码…')
        self.composer.plus.clicked.connect(self._plus_menu)
        self.composer.edit.image_pasted.connect(lambda img: self._qr_from_images([img], '截图'))      # Ctrl+V 粘贴截图
        self.chip_cover = Chip('封面', 'image', checkable=True, tip='下载视频时，把封面另存为与视频同名的 JPG')
        self.chip_dm = Chip('弹幕', 'danmaku', checkable=True, tip=danmaku_chip_tip(self.settings))
        self.chip_sub = Chip('字幕', 'subtitles', checkable=True,
                             tip='同时下载字幕（B站 CC 字幕、YouTube 字幕等，SRT 格式；语言可在设置里选）')
        for chip, key in ((self.chip_cover, 'save_cover'), (self.chip_dm, 'save_danmaku'), (self.chip_sub, 'save_subs')):
            chip.setChecked(getattr(self.settings, key))
            chip.toggled.connect(lambda on, k=key: self._toggle_setting(k, on))
            self.composer.left.addWidget(chip)
        self.chip_hdr = Chip('HDR', 'sun', checkable=True,
                             tip='打开：清晰度列表里多出 HDR / 杜比视界版本（任何电脑都能下载，在 HDR 屏幕上看效果最好）；关闭：只列普通版本')
        self.chip_hdr.setChecked(self.settings.show_hdr)
        self.chip_hdr.toggled.connect(lambda on: (self._toggle_setting('show_hdr', on), self.setting_changed('show_hdr')))
        self.composer.left.addWidget(self.chip_hdr)
        cloud_chip = self._cloud_chip(Chip)
        if cloud_chip is not None:
            self.composer.left.addWidget(cloud_chip)
            self._cloud_sync_chip()
        bv.addWidget(self.composer)
        under = QHBoxLayout()
        under.setContentsMargins(Composer.SHADOW + 2, 0, Composer.SHADOW + 2, 0)
        self.folder_btn = SelectButton('', 'folder')
        self.folder_btn.clicked.connect(self._folder_menu)
        self.preset_btn = SelectButton('')
        self.preset_btn.clicked.connect(self._preset_menu)
        under.addWidget(self.folder_btn)
        under.addStretch(1)
        under.addWidget(self.preset_btn)
        bv.addLayout(under)
        self.composer_box = box
        self.hero_slot.addWidget(box)
        self._update_folder_btn()
        self._update_preset_btn()
        return page

    def _build_clip_bar(self):
        bar = Card(radius=12)
        h = QHBoxLayout(bar)
        h.setContentsMargins(12, 6, 6, 6)
        h.setSpacing(8)
        self.clip_icon = QLabel()
        h.addWidget(self.clip_icon)
        self.clip_label = ElidedLabel('', 'metaStrong')
        h.addWidget(self.clip_label, 1)
        h.addWidget(button('解析', self._parse_clip, 'primary'))
        x = IconButton('x', '忽略', size=30, icon_size=16)
        x.clicked.connect(self._hide_clip_bar)
        h.addWidget(x)
        bar.setContentsMargins(Composer.SHADOW, 0, Composer.SHADOW, 0)
        wrap = clear_widget()
        wl = QHBoxLayout(wrap)
        wl.setContentsMargins(Composer.SHADOW, 0, Composer.SHADOW, 2)
        wl.addWidget(bar)
        wrap.hide()
        return wrap

    def _update_parse_mode(self):
        n = len(self.rows) + len(self.pan_cards) + len(self.tg_cards) + (1 if self.sniff_card is not None else 0) + len(self._ss.auto_cards)  # [stream-sniffer]
        if not n:
            self.fresh = False
        has = bool(n) and not self.fresh       # 有结果、且没点「解析新链接」时显示结果列表
        if hasattr(self, 'back_chip'):
            self.back_chip.setText(f'回到刚才的 {n} 个解析结果')
            self.back_chip.setVisible(self.fresh)
        want = 1 if has else 0
        slot = self.dock_slot if has else self.hero_slot
        if self.composer_box.parentWidget() is not None and slot.indexOf(self.composer_box) < 0:
            other = self.hero_slot if has else self.dock_slot
            other.removeWidget(self.composer_box)
            slot.addWidget(self.composer_box)
        self.composer.set_min_lines(1 if has else 2)
        self.parse_head.setVisible(has)
        if self.parse_stack.currentIndex() != want:
            self.parse_stack.setCurrentIndex(want)
            if not has:
                self._new_greeting()
        self._place_toast()

    def _new_greeting(self):
        from .gui import greeting
        self._greet_slot = greetings.slot()
        self.greeting.setText(greeting(self.settings.nickname))

    def _refresh_greeting(self):
        """软件一直开着时，时段变了（比如下午 → 晚上、过了零点）就换一句问候语。"""
        if self.parse_stack.currentIndex() == 0 and getattr(self, '_greet_slot', None) != greetings.slot():
            self._new_greeting()

    def _update_folder_btn(self):
        d = self.settings.download_dir
        self.folder_btn.setText(os.path.basename(d.rstrip('\\/')) or d)
        self.folder_btn.setToolTip(f'保存到：{d}')

    def _update_preset_btn(self):
        name, _, tip = PRESET_BY_KEY.get(self.settings.preset, PRESET_BY_KEY['pick'])
        self.preset_btn.setText(f'清晰度：{name}')
        self.preset_btn.setToolTip('一键给所有解析结果选清晰度' + (f'\n{tip}' if tip else ''))

    def _preset_value(self):
        return PRESET_BY_KEY.get(self.settings.preset, PRESET_BY_KEY['pick'])[1]

    def _preset_menu(self):
        m = ui.popup_menu(self)
        group = QActionGroup(m)
        for key, name, _, tip in PRESETS:
            a = m.addAction(name + (f'　{tip}' if tip else ''))
            a.setCheckable(True)
            a.setChecked(key == self.settings.preset)
            a.triggered.connect(lambda _=False, k=key: self._set_preset(k))
            group.addAction(a)
        m.exec(self.preset_btn.mapToGlobal(QPoint(0, self.preset_btn.height() + 4)))

    def _set_preset(self, key):
        audio_changed = (key in AUDIO_PRESETS) != (self.settings.preset in AUDIO_PRESETS)
        self.settings.preset = key
        self._save_settings()
        self._update_preset_btn()
        if audio_changed:           # 下拉框里要不要列视频变了：重画解析结果
            for row in self.rows.values():
                if row.state == 'ok':
                    self._render_result(row)
        else:
            self._apply_preset_all()

    def _folder_menu(self):
        ui.folder_menu(self, self.folder_btn, self.settings.download_dir, self._open_dir, self._choose_dir, self._set_dir)

    def _plus_menu(self):
        m = ui.popup_menu(self)
        m.addAction(icons.icon('clipboard', c('text2')), '粘贴剪贴板里的链接并解析', self._paste_and_parse)
        m.addAction(icons.icon('file_text', c('text2')), '从文本文件导入链接…', self._import_links)
        m.addAction(icons.icon('magnet', c('text2')), '打开种子文件（.torrent）…', self._open_torrent_files)
        m.addAction(icons.icon('qr', c('text2')), '识别图片里的二维码…', self._qr_pick_files)
        m.addAction(icons.icon('globe', c('text2')), '从网页里找视频…', lambda: self.sniff_prompt())
        m.addAction(icons.icon('search', c('text2')), '打开网页嗅探工作台…', lambda: self.open_stream_sniffer())  # [stream-sniffer]
        m.addAction(icons.icon('brand_telegram', c('text2')), '我的 Telegram 对话…', self.tg_pick_channel)
        m.addSeparator()
        m.addAction(icons.icon('settings', c('text2')), '下载选项…', lambda: self._open_settings('download'))
        m.addAction(icons.icon('user', c('text2')), '网盘账号…', lambda: self._open_settings('network'))
        m.exec(self.composer.plus.mapToGlobal(QPoint(0, self.composer.plus.height() + 4)))

    # ------------------------------------------------------------ 解析
    def _submit_text(self, text, done=None, *, preserve=False):
        """网盘和 Telegram 分别识别，收齐后一次提交。没这两种链接时直接处理。"""
        text = core.unwrap_links(text)
        parts = {}

        def got(kind, links, error=''):
            parts[kind] = links, error
            if len(parts) < 2:
                return
            shares, err = parts['pan']
            result = self._submit_detected(text, shares, parts['tg'][0], err, preserve=preserve)
            if done:
                done(result)

        if pan.has_pan_link(text):
            self.pan.detect(text, lambda links, error: got('pan', links, error))
        else:
            got('pan', [])
        self.tg_detect(text, lambda links: got('tg', links))

    def _submit_detected(self, text, shares, tg_links, error, *, preserve=False):
        """返回 (新增数, 识别数)，没有链接返回 None。"""
        self._pan_last_hit = None
        urls = [u for u in core.extract_urls(pan.without_magnets(text)) if not pan.is_pan_url(u) and not is_tg_url(u)]
        if not urls and not shares and not tg_links:
            if error:
                self.notify(f'没法解析这个链接：{error}', 'error')
                return 0, 0
            return None
        if self.fresh:
            # 点过「解析新链接」：这是新的一批，清掉之前的解析结果（正在进行的下载不受影响）
            if not preserve:
                self._clear_results()
            self.fresh = False
            self._update_parse_mode()
        added = self._submit_urls(urls) if urls else 0
        n_pan = self._pan_submit_links(shares) if shares else 0
        n_pan += self._tg_submit_links(tg_links) if tg_links else 0
        if n_pan and not added:
            self._go('parse')
            QTimer.singleShot(0, lambda: self.res_scroll.verticalScrollBar().setValue(0))
        return added + n_pan, len(urls) + len(shares) + len(tg_links)

    def _notify_submitted(self, res):
        added, total = res
        if not total:
            return
        skipped = total - added
        self.notify(f'开始解析 {added} 个链接' + (f'（{skipped} 个已在列表中）' if skipped else '') if added
                    else '这些链接已经在列表里了')

    def _paste_and_parse(self):
        clip = QGuiApplication.clipboard()
        text = clip.text()
        if text.strip():
            self._go('parse')
            self.composer.edit.setPlainText(text)
            self._parse_input()
        elif clip.mimeData() is not None and clip.mimeData().hasImage():      # 剪贴板里是截图：识别二维码
            self._qr_from_images([clip.image()], '截图')
        else:
            self.notify('剪贴板里没有文字', 'error')

    # 二维码（网盘分享海报、微信 / QQ 截图）---------------------------------
    def _qr_pick_files(self):
        from .qr_import import IMAGE_EXTS
        paths, _ = QFileDialog.getOpenFileNames(self, '识别图片里的二维码', '',
                                                '图片 (' + ' '.join('*' + e for e in IMAGE_EXTS) + ');;所有文件 (*)')
        if paths:
            self._qr_from_files(paths)

    def _qr_from_files(self, paths):
        from PySide6.QtGui import QImage
        imgs = []
        for p in paths:
            img = QImage(p)
            if img.isNull():
                self.notify(f'打不开这张图片：{os.path.basename(p)}', 'error')
            else:
                imgs.append(img)
        if imgs:
            self._qr_from_images(imgs, '图片')

    def _qr_from_images(self, imgs, what='图片'):
        """识别几张图里的二维码，链接照常解析（网盘分享、视频都行）"""
        from . import qr_import
        texts = []
        try:
            for img in imgs:
                texts += [t for t in qr_import.decode_qimage(img) if t not in texts]
        except Exception as e:  # noqa: BLE001
            self.notify(f'识别二维码失败：{e}', 'error')
            return
        text, msg, kind = qr_import.explain(texts)
        self._append_log('info', f'识别{what}里的二维码：{len(texts)} 个' + (f'（{texts[0][:80]}）' if texts else ''))
        if not text:
            self.notify(msg, kind)
            return
        self._go('parse')

        def submitted(res):
            if res is None:
                self.notify('二维码里的链接这里解析不了：' + text.splitlines()[0][:60], 'warning')
                return
            self.notify(msg, kind)

        self._submit_text(text, submitted)

    def _import_links(self):
        path, _ = QFileDialog.getOpenFileName(self, '从文本文件导入链接', '', '文本文件 (*.txt *.csv *.md);;所有文件 (*)')
        if not path:
            return
        try:
            with open(path, encoding='utf-8', errors='replace') as f:
                text = f.read()
        except OSError as e:
            self.notify(f'读取失败：{e}', 'error')
            return

        def submitted(res):
            if res is None:
                self.notify('文件里没有找到链接', 'error')
                return
            self._notify_submitted(res)

        self._submit_text(text, submitted)

    def _open_torrent_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self, '打开种子文件', '', '种子文件 (*.torrent);;所有文件 (*)')
        if paths:
            self._submit_torrent_files(paths)

    def _submit_torrent_files(self, paths):
        """本地的 .torrent 文件交给网盘引擎（引擎认「一整行是种子文件路径」）"""

        def submitted(res):
            if res is None or not res[1]:
                self.notify('没能打开种子文件' + ('' if self.pan.alive else f'：{self.pan.error or "解析组件还没启动好"}'),
                            'error')
                return
            self._notify_submitted(res)

        self._submit_text('\n'.join(os.path.normpath(p) for p in paths), submitted)

    def _parse_input(self):
        text = self.composer.text()

        def submitted(res):
            if res is None:
                self.notify(core.no_link_reason(text) or '没有识别到链接', 'error')
                return
            if res[1] and self.composer.text() == text:
                self.composer.clear()
            self._notify_submitted(res)

        self._submit_text(text, submitted)

    def _submit_urls(self, urls, force=False, auto_download=False, from_collection=False, playlets=None):
        if self.fresh and urls:
            # 点过「解析新链接」：这是新的一批，清掉之前的解析结果（正在进行的下载不受影响）
            self._clear_results()
            self.fresh = False
        existing = {r.url for r in self.rows.values() if r.state != 'error'}
        added = 0
        for url in urls:
            if not force and url in existing:
                continue
            existing.add(url)
            # 新解析的放在最上面；一次加入多个时保持原来的先后顺序
            token = self._new_row(url, at=added)
            row = self.rows[token]
            row.auto_download, row.from_collection = auto_download, from_collection
            row.playlet = playlets.get(url) if playlets else None
            self._start_parse(token)
            added += 1
        if added:
            self._go('parse')
            QTimer.singleShot(0, lambda: self.res_scroll.verticalScrollBar().setValue(0))
        return added

    def _new_row(self, url, after_token=None, at=None):
        token = self._next_token
        self._next_token += 1
        row = ResultRow(token, url)
        row.card = ResultCard()
        row.card.setContextMenuPolicy(Qt.CustomContextMenu)
        row.card.customContextMenuRequested.connect(
            lambda pos, t=token: self._result_menu(t, self.rows[t].card.mapToGlobal(pos)) if t in self.rows else None)
        self.rows[token] = row
        n = self.res_list.count() - 1          # 最后一项是弹簧
        idx = n if at is None else min(at, n)
        if after_token is not None and after_token in self.rows:
            i = self.res_list.indexOf(self.rows[after_token].card)
            if i >= 0:
                idx = i + 1
        self.res_list.insertWidget(idx, row.card)
        row.card.setMinimumHeight(128)          # 内容还没画出来：先按大致的高度占好位置
        self._render_queue.append(token)
        if not self._render_timer.isActive():
            self._render_timer.start(0)
        self._update_res_label()
        return token

    def _render_batch(self):
        """一次加入很多链接（从合集里选几百个视频）时，卡片内容分批画：每轮最多 20 张，界面不会卡住一大下。"""
        n = 0
        while self._render_queue and n < 20:
            row = self.rows.get(self._render_queue.pop(0))
            if row is None or not row.pending_render:
                continue
            row.pending_render = False
            if shiboken6.isValid(row.card):
                row.card.setMinimumHeight(0)
                self._render_result(row)
            n += 1
        if self._render_queue:
            self._render_timer.start(0)

    def _start_parse(self, token):
        row = self.rows[token]
        row.state, row.error, row.status_text, row.outdated, row.why = 'parsing', '', '', False, None
        self._render_result(row)
        self._update_res_label()
        self.parser.submit(
            row.url,
            lambda url, video, t=token: self.bridge.parsed.emit(t, video),
            lambda url, msg, raw, t=token: self.bridge.parse_failed.emit(t, msg, raw),
            lambda url, col, t=token: self.bridge.expanded.emit(t, col),
            probe=not row.from_collection,
            on_status=lambda url, text, t=token: self.bridge.parse_status.emit(t, text),
            extra=row.extra, wanted=lambda t=token: t in self.rows,
        )

    def _on_parse_status(self, token, text):
        row = self.rows.get(token)
        if row is None or row.state != 'parsing':
            return
        row.status_text = text
        if row.status_label is not None and shiboken6.isValid(row.status_label):
            row.status_label.setText(text or '正在解析…')

    def _on_parsed(self, token, video):
        row = self.rows.get(token)
        if row is None:
            return
        if row.state == 'ok':
            # 同一链接解析出多个视频（如带多个视频的推文）：追加新行
            token = self._new_row(row.url, after_token=token)
            row = self.rows[token]
        if row.playlet:
            if not collection.apply_playlet(video.info, row.playlet):
                msg = '作品编号和所选短剧不符，请重新打开短剧选集'
                self._on_parse_failed(token, explain.Why(msg), msg)
                return
            video.title = video.info['title']
        row.state, row.video = 'ok', video
        self._render_result(row)
        self._update_res_label()
        self._bili_recheck_soon()           # 能解析说明网络通了：左下角还显示「连不上 B站」的话马上重查
        self._record_parse(VIDEO, video_key(video.info), video.title, video.platform, video.uploader,
                           video.info.get('webpage_url') or row.url,
                           core.short_summary(video.info, video.options, fmt_duration(video.duration)))
        if row.cover_url:
            self.thumbs.request(row.cover_url, video.info.get('webpage_url') or row.url)
        if row.auto_download:
            row.auto_download = False
            self._download_row(token, quiet=True)

    def _on_parse_failed(self, token, why, raw):
        row = self.rows.get(token)
        if row is None:
            return
        if row.extra is None and why.act == explain.SNIFF and row.url.startswith(('http://', 'https://')):
            # 没有专门解析器的网站（或者它不让软件直接读，403）：不报错，直接转去网页里找视频（读网页源码，必要时后台打开网页播放一下）
            at = self.res_list.indexOf(row.card) if row.card is not None and shiboken6.isValid(row.card) else 0
            self._append_log('info', f'{row.url} {why.head}，改为从网页里找视频')
            self._remove_result(token)
            self.stream_sniff_auto(row.url, at=max(0, at))  # [stream-sniffer]
            return
        if self._ss_handle_auto_parse_failed(token):  # [stream-sniffer]
            return  # [stream-sniffer]
        why = replace(why, head=logsafe.redact(why.head), body=logsafe.redact(why.body))
        raw = logsafe.redact(raw)
        row.state, row.why, row.error, row.error_raw = 'error', why, why.text, raw
        row.outdated = core.looks_outdated(raw) and not why.dead
        self._render_result(row)
        self._update_res_label()
        self._append_log('error', f'解析失败 {row.url}\n    {raw}')
        if row.outdated and not self._core_new and not self._core_checked_on_failure:
            # 报错像是解析内核过期了：马上查一次有没有新内核（每次启动最多一次）
            self._core_checked_on_failure = True
            self._check_core_update()

    def _on_expanded(self, token, col):
        """粘贴的是 B站 主页 / 收藏夹 / 播放列表等：卡片留着当「列表卡片」（点「选择视频」随时再打开选集），
        记一条解析记录（历史记录里点一下就能重新打开），然后先弹出选集让用户勾选要哪些视频。"""
        row = self.rows.get(token)
        if row is None:
            return
        if row.state != 'parsing':          # 同一个链接已经解析出了视频（少见）：只弹选集
            self._choose_episodes(col)
            return
        row.state, row.collection = 'list', col
        self._render_result(row)
        self._update_res_label()
        info = ' · '.join(x for x in (collection.kind_label(col), collection.summary(col)) if x)
        self._record_parse(VIDEO, col.get('pkey') or f'list:{row.url}', col.get('title') or row.url,
                           col.get('platform') or '', col.get('uploader') or '', row.url, info,
                           len(col.get('entries') or []))
        self._open_list(token)

    def _open_list(self, token):
        """列表卡片的「选择视频」：打开选集窗口；关掉后卡片上的说明跟着更新（选集里可能换了来源）"""
        row = self.rows.get(token)
        if row is None or row.collection is None:
            return
        self._choose_episodes(row.collection)
        row = self.rows.get(token)
        if row is not None and row.state == 'list' and row.card is not None and shiboken6.isValid(row.card):
            self._render_result(row)

    def _choose_episodes(self, col):
        if col.get('sources'):          # B站 主页 / 我的收藏夹：选集窗口里可以换列表
            from . import bili_lists
            proxy = self.settings.proxy

            def loader(c, key):
                return bili_lists.switch(c, key, proxy)

            def post_loader(source, cursor, seen):
                return bili_lists.post_page(source, cursor, seen, proxy=proxy)
        else:
            loader = post_loader = None
        dlg = EpisodeDialog(col, {r.url for r in self.rows.values()}, self, loader=loader, post_loader=post_loader)
        if not dlg.exec() or not dlg.selected:
            return
        n = self._submit_urls([e['url'] for e in dlg.selected], auto_download=dlg.auto_download, from_collection=True,
                              playlets={e['url']: e['playlet'] for e in dlg.selected if e.get('playlet')})
        tip = '，解析完自动下载' if dlg.auto_download else ''
        self.notify(f'已加入 {n} 个视频{tip}' if n else '选中的视频都已经在列表里了', 'ok' if n else 'info')

    def _open_collection(self, token):
        row = self.rows.get(token)
        if not (row and row.video and row.video.collection):
            return
        col = row.video.collection
        if col.get('entries') is not None:
            self._choose_episodes(col)
            return
        if col.get('loading'):
            return
        col['loading'] = True
        self.notify(f'正在获取「{col.get("title") or "频道"}」的视频列表…')

        def work():
            from . import collection
            try:
                collection.load_lazy(col, lambda u: core.Parser._flat(u, self.settings))
                self.bridge.collection_loaded.emit(token, col, '')
            except Exception as e:  # noqa: BLE001
                self.bridge.collection_loaded.emit(token, col, core.friendly_error(e)[0])
        threading.Thread(target=work, daemon=True).start()

    def _on_collection_loaded(self, token, col, error):
        col['loading'] = False
        if error:
            self.notify(f'获取视频列表失败：{error}', 'error')
            return
        row = self.rows.get(token)
        if row and row.state == 'ok':
            self._render_result(row)
        self._choose_episodes(col)

    def _render_result(self, row):
        if row.pending_render:          # 还在排队：轮到它时按那时候的状态画
            return
        token = row.token
        body = clear_widget()
        h = QHBoxLayout(body)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(16)
        cover = CoverView(176, 99, radius=10)
        cover.clicked.connect(lambda: self._preview_cover(token))
        row.cover, row.combo, row.badge, row.dl_btn, row.spark, row.dm_tag = cover, None, None, None, None, None
        row.status_label = None
        h.addWidget(cover, 0, Qt.AlignTop)
        col = QVBoxLayout()
        col.setSpacing(7)
        h.addLayout(col, 1)

        if row.state == 'ok':
            self._render_video(row, token, cover, col)
        elif row.state == 'list':
            self._render_collection(row, token, cover, col)
        else:
            self._render_status(row, token, cover, col)

        row.card.set_body(body)
        self._update_badge(row)
        # 卡片里的下载进度
        for tid, t in self.task_row.items():
            if t == token and tid not in self.task_lines:
                task = next((x for x in self.manager.tasks if x.id == tid), None)
                if task:
                    self._add_task_line(task, row)

    def _render_video(self, row, token, cover, col):
        v = row.video
        cover.set_placeholder(v.platform)
        pm = self.thumbs.get(row.cover_url)
        if pm:
            cover.set_pixmap(pm)
        elif row.cover_url:             # 缩略图缓存有上限，被挤掉的重新要一次（原图在磁盘上，不用再下载）
            self.thumbs.request(row.cover_url, v.info.get('webpage_url') or row.url)
        title = ElidedLabel(v.title, 'cardTitle')
        title.set_full_text(v.title, f'{v.title}\n{row.url}')
        col.addWidget(title)
        line = ui.TagFlow()         # 窗口窄、标签多时换行
        line.addWidget(PlatformTag(v.platform))
        badge = ui.IconTag('check', '', 'ok', 'tint_ok')       # 对勾是画出来的图标，不是文字符号
        badge.hide()           # 放进卡片后再由 _update_badge 决定是否显示
        row.badge = badge
        line.addWidget(badge)
        if core.has_danmaku(v.info):
            text, tip = danmaku_tag(self.settings)
            row.dm_tag = label(text, 'tagAccent')
            row.dm_tag.setToolTip(tip)
            line.addWidget(row.dm_tag)
        cm_url = v.info.get('webpage_url') or row.url
        if (v.platform.startswith('B站') or v.platform == 'YouTube') and comments.supported(cm_url):
            n = v.info.get('comment_count') or 0
            cm = Chip((f'评论 {n / 10000:.1f}万'.replace('.0万', '万') if n >= 10000 else f'评论 {n}') if n else '评论', 'chat', height=24, font_px=12,
                      tip='抓取这个视频的评论区（可以选条数、楼中楼、图片），导出成网页 / Excel / CSV')
            cm.clicked.connect(lambda: self.open_comments(cm_url, v.title, v.info.get('comment_count') or 0))
            line.addWidget(cm)
        human, autos = core.pick_subtitles(v.info, self.settings.sub_langs)
        if human or autos:
            names = [core.sub_name(x) for x in human] + [core.sub_name(x, True) for x in autos]
            all_langs = [x for x in (v.info.get('subtitles') or {}) if x not in ('danmaku', 'live_chat')]
            t = label('字幕 ' + '/'.join(names), 'tagInfo')
            t.setToolTip(f'将下载：{"、".join(names)}\n该视频共有 {len(all_langs)} 种人工字幕')
            line.addWidget(t)
        if v.platform == '网页' and row.extra is None:
            sb = Chip('找网页里的其它视频', 'globe', height=24, font_px=12,
                      tip='这个网站没有专门的解析器，这里是从网页里直接找到的视频，可能不全。\n'
                          '点这里读网页源码、必要时在后台打开网页播放一下，把里面的视频地址都找出来（不会弹出窗口）')
            sb.clicked.connect(lambda: self.sniff_start(row.url))
            line.addWidget(sb)
        colinfo = v.collection
        if colinfo and colinfo.get('entries') is None and colinfo.get('kind') != '频道视频':
            # 还没读的合集（抖音）：先显示第几集，点了再去读整个合集
            pos = collection.position(colinfo)
            n = colinfo.get('episodes')
            cb = Chip(f'{colinfo["kind"]} {pos} · 选集'.replace('  ', ' '), 'list', height=24, font_px=12,
                      tip=f'{colinfo["kind"]}「{colinfo.get("title") or ""}」' + (f'共 {n} 个视频，' if n else '') +
                          '点击列出全部视频，选择要下载哪几个')
            cb.clicked.connect(lambda: self._open_collection(token))
            line.addWidget(cb)
        elif colinfo and colinfo.get('entries') is None:
            cb = Chip('频道视频 · 选集', 'list', height=24, font_px=12,
                      tip=f'列出频道「{colinfo.get("title") or ""}」的全部视频（最多 1000 个），勾选要下载的\n'
                          '（YouTube 的分享按钮会去掉列表信息；想下载某个播放列表，请复制浏览器地址栏里带 list= 的链接）')
            cb.clicked.connect(lambda: self._open_collection(token))
            line.addWidget(cb)
        elif colinfo:
            pos = collection.position(colinfo)
            cb = Chip(f'{colinfo["kind"]} {pos} · 选集', 'list', height=24, font_px=12,
                      tip=f'{colinfo["kind"]}「{colinfo.get("title") or ""}」共 {len(colinfo["entries"])} 个视频，'
                          '点击选择要下载哪几个')
            cb.clicked.connect(lambda: self._open_collection(token))
            line.addWidget(cb)
        gallery, live = core.is_gallery(v.info), bool(v.info.get('is_live'))
        if gallery:
            t = label('图文', 'tagInfo')
            t.setToolTip('图片帖：下载时所有图片存进一个以标题命名的文件夹' +
                         ('（实况图的视频和图片同名，放在一起）' if '实况' in core.gallery_summary(v.info) else ''))
            line.addWidget(t)
        meta_txt = ' · '.join(x for x in (v.uploader, core.short_summary(v.info, v.options, fmt_duration(v.duration))) if x)
        line.addWidget(ElidedLabel(meta_txt, 'meta'))
        col.addLayout(line)
        if gallery and len(v.info.get('vd_gallery') or []) > 1:      # 一排小缩略图：点一下选择要哪几张
            from .gallery_ui import GalleryStrip, open_picker
            col.addSpacing(6)
            strip = GalleryStrip(core.gallery_items(v.info), self.gallery_images, row.pick)
            strip.clicked.connect(lambda _=False: open_picker(self, token))
            col.addWidget(strip)
        col.addStretch(1)

        act = QHBoxLayout()
        act.setSpacing(4)
        combo = Combo()
        shown = v.options
        if self.settings.preset in AUDIO_PRESETS:      # 「全部仅音频」：列表里只放音频
            shown = [o for o in v.options if o.kind == 'audio' or o.selection == row.picked]
            if not shown and any(o.kind == 'video' for o in v.options):
                combo.addItem('没有可用的音轨，请切换清晰度预设')
            elif not shown:
                shown = v.options
        for opt in shown:
            combo.addItem(core.picked_label(opt.label, v.info, row.pick) if opt.kind == 'gallery' else opt.label, opt)
        if v.locked:
            need = '需要大会员账号' if bilibili.is_logged_in() else '左下角头像菜单里扫码登录 B站'
            combo.addItem(icons.icon('lock', c('text3'), 16), f'{v.locked}（{need}）')
            combo.model().item(combo.count() - 1).setEnabled(False)
            combo.setToolTip(f'未解锁的清晰度：{v.locked}')
        combo.setMinimumWidth(200)
        combo.setMaximumWidth(380)
        combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        row.combo = combo
        self._apply_preset(row)
        if row.picked:          # 改了编码偏好 / HDR / 字幕语言后卡片重画：手动选好的清晰度还在列表里就选回去
            keep = next((i for i in range(combo.count())
                         if combo.itemData(i) is not None and combo.itemData(i).selection == row.picked), -1)
            if keep >= 0:
                combo.setCurrentIndex(keep)
            else:
                row.picked = None
        combo.activated.connect(lambda i, r=row, cb=combo: setattr(
            r, 'picked', cb.itemData(i).selection if cb.itemData(i) is not None else None))
        act.addWidget(combo, 1)
        act.addStretch()            # 下拉框先占，到最宽了剩下的才空着
        for icon, tip, slot in (('scissors', '只下载其中一段（输入起止时间）', lambda: self._download_section(token)),
                                ('image', '保存封面到下载目录', lambda: self._save_cover(token)),
                                ('more', '更多', None)):
            if gallery and icon != 'more':
                continue            # 图文没有「片段」；封面就是第一张图，下载时一起存
            if live and icon == 'scissors':
                continue
            b = IconButton(icon, tip, size=34, icon_size=18)
            if slot:
                b.clicked.connect(slot)
            else:
                b.clicked.connect(lambda _=False, bb=b: self._result_menu(token, bb.mapToGlobal(
                    QPoint(0, bb.height() + 4))))
            if icon == 'image' and not row.cover_url:
                b.setEnabled(False)
                b.setToolTip('这个视频没有封面')
            act.addWidget(b)
        act.addSpacing(4)
        dl = button('录制' if live else '下载', lambda: self._download_row(token), 'primary',
                    icon='record' if live else 'download')
        row.dl_btn = dl
        act.addWidget(dl)
        col.addLayout(act)

    def _render_collection(self, row, token, cover, col):
        lst = row.collection or {}
        platform = lst.get('platform') or ''
        cover.set_placeholder(platform)
        name = lst.get('title') or row.url
        title = ElidedLabel(name, 'cardTitle')
        title.set_full_text(name, f'{name}\n{row.url}')
        col.addWidget(title)
        line = QHBoxLayout()
        line.setSpacing(6)
        if platform:
            line.addWidget(PlatformTag(platform))
        line.addWidget(label(collection.kind_label(lst), 'tagInfo'))
        line.addWidget(ElidedLabel(' · '.join(x for x in (lst.get('uploader') if lst.get('uploader') != name else '',
                                                          collection.summary(lst)) if x), 'meta'), 1)
        col.addLayout(line)
        col.addStretch(1)
        act = QHBoxLayout()
        act.setSpacing(6)
        act.addStretch(1)
        act.addWidget(button('移除', lambda: self._remove_result(token), 'ghost'))
        act.addWidget(button('选择视频…', lambda: self._open_list(token), 'primary',
                             '打开列表，勾选要下载的视频（可以换列表、全选）', 'list'))
        col.addLayout(act)

    def _render_status(self, row, token, cover, col):
        title = ElidedLabel(row.url, 'cardTitleDim')
        title.set_full_text(row.url)
        col.addWidget(title)
        status = QHBoxLayout()
        status.setSpacing(8)
        if row.state == 'parsing':
            cover.set_placeholder('')
            spark = Spark(36, cover)
            spark.move((cover.width() - 36) // 2, (cover.height() - 36) // 2)
            spark.set_busy(True)
            row.spark = spark
            row.status_label = label(row.status_text or '正在解析…', 'meta')
            status.addWidget(row.status_label)
            status.addStretch(1)
            col.addLayout(status)
            col.addStretch(1)
            act = QHBoxLayout()
            act.addStretch(1)
            act.addWidget(button('移除', lambda: self._remove_result(token), 'ghost'))
        else:
            cover.set_placeholder('解析失败')
            # 出了什么事（红字）+ 怎么办：全部显示，放不下就换行。以前只有一行、长了就截断，「怎么办」正好看不到
            why, head = row.why, row.why.head
            if row.outdated and head == core.OUTDATED_TEXT and self._core_latest and not self._core_new:
                head = core.OUTDATED_LATEST_TEXT
            icon = QLabel()
            icon.setPixmap(icons.pixmap('alert', c('err'), 16))
            icon.setFixedHeight(19)
            status.addWidget(icon, 0, Qt.AlignTop)
            err = label(head, 'whyHead', wrap=True)
            status.addWidget(err, 1)
            col.addLayout(status)
            for lab in (err, label(why.body, 'whyBody', wrap=True) if why.body else None):
                if lab is not None:
                    lab.setTextInteractionFlags(Qt.TextSelectableByMouse)
                    lab.setToolTip(ui.plain_tip(logsafe.redact(row.error_raw)))
                    if lab is not err:
                        col.addWidget(lab)
            col.addStretch(1)
            act = QHBoxLayout()
            act.setSpacing(6)
            if why.help:
                act.addWidget(button('看详细步骤', lambda: self._show_help(why.help), 'link', icon='help'))
            act.addStretch(1)
            act.addWidget(button('移除', lambda: self._remove_result(token), 'ghost'))
            if not why.dead:
                act.addWidget(button('重试', lambda: self._start_parse(token), icon='refresh'))
            if why.act == explain.PROXY:
                act.addWidget(button('代理设置', lambda: self._open_settings('network'), '',
                                     '确认代理软件开着；也可以在这里填代理地址', 'globe'))
            elif (row.extra is None and row.url.startswith(('http://', 'https://')) and not why.dead
                  and why.act not in (explain.LOGIN, explain.AGAIN)):
                act.addWidget(button('从网页里找视频', lambda: self.sniff_start(row.url), '',
                                     '读这个网页的源码、必要时在后台打开网页播放一下，把里面的视频地址找出来（不会弹出窗口）',
                                     'globe'))
            if why.act in (explain.LOGIN, explain.AGAIN, explain.MAYBE):
                bili, yuanbao = why.site == 'bilibili.com', why.site == 'tencent.com'      # 视频号：登录的不是微信，是元宝
                act.addWidget(button('扫码登录 B站' if bili else '登录元宝' if yuanbao else
                                     {explain.LOGIN: '去登录', explain.AGAIN: '重新登录'}.get(why.act, '登录这个网站'),
                                     lambda: self._login_for_row(token), '' if why.act == explain.MAYBE else 'primary',
                                     'B站用扫码登录（左下角头像菜单里也有）' if bili else
                                     '打开浏览器窗口登录腾讯元宝，登录好以后自动解析视频号' if yuanbao else
                                     '打开浏览器窗口登录这个网站，登录好以后自动重新解析', 'user'))
            if row.outdated and self._core_new:
                act.addWidget(button('更新内核后重试', self._update_core_and_retry, 'primary',
                                     f'解析内核有新版本 {self._core_new}：更新后自动重启软件，并重新解析这个链接', 'refresh'))
        col.addLayout(act)

    def _show_help(self, title):
        from .help_ui import show_entry
        show_entry(self, title)

    def _login_for_row(self, token):
        """失败卡片上的「去登录」：登录好以后重新解析。"""
        row = self.rows.get(token)
        if row is not None:
            self.login_for_url(row.url)

    def login_for_url(self, url, then=None):
        """在内置浏览器里登录这个链接所在的网站。登录好了：之前因为没登录失败的卡片自动重新解析，再做 then"""
        from . import login_check, login_ui, site_login
        if login_check.key_of(url) == 'bilibili.com':
            self._bili_login(True)          # B站有自己的扫码登录（成功后会自动重新解析 B站的卡片）
            return
        site = site_login.guess(url)
        if site is None:
            self._open_settings('network')
            return
        if login_ui.login(self, site):
            self._after_site_login(site)
            if then:
                then()
        elif self.settings_panel is not None:
            self.settings_panel.refresh_sites()

    def _after_site_login(self, site):
        """登录了一个网站：之前失败的、这个网站的卡片自动重新解析。"""
        from . import login_check
        again = [token for token, row in self.rows.items()
                 if row.state == 'error' and not row.why.dead and login_check.key_of(row.url) == site.key]
        for token in again:
            self._start_parse(token)
        if self.settings_panel is not None:
            self.settings_panel.refresh_sites()

    def _remove_result(self, token):
        row = self.rows.pop(token, None)
        if row and row.card:
            self.res_list.removeWidget(row.card)
            for sp in row.card.findChildren(Spark):
                sp.set_busy(False)
            row.card.deleteLater()
        for tid in [tid for tid, t in self.task_row.items() if t == token]:
            self.task_lines.pop(tid, None)
            self.task_row.pop(tid, None)
        self._update_res_label()

    def _clear_results(self):
        for token in list(self.rows):
            self._remove_result(token)
        self._render_queue.clear()
        self._pan_clear_cards()
        self._tg_clear_cards()
        self.sniff_remove(update=False)
        self._ss_clear_auto_cards()  # [stream-sniffer]
        # 不再显示的封面缩略图马上释放（下载页里的任务还在用的留着）
        self.thumbs.release(tv.cover_url for tv in self.task_views.values() if shiboken6.isValid(tv))
        self._update_res_label()

    def _failed_cards(self):
        """没解析成功的：(视频卡片的编号, 网盘和 Telegram 卡片)"""
        cards = [card for d in (self.pan_cards, self.tg_cards) for card in d.values()
                 if shiboken6.isValid(card) and card.state == 'error']
        return [t for t, r in self.rows.items() if r.state == 'error' and not r.why.dead], cards       # 链接不对的，重试也没用

    def _retry_failed(self):
        tokens, cards = self._failed_cards()
        for token in tokens:
            self._start_parse(token)
        for card in cards:
            card.open()

    def _update_res_label(self):
        """更新「x / y 个视频」和首页 / 结果页的切换。一批解析结果一个个回来时合并成一次。"""
        if not self._res_label_timer.isActive():
            self._res_label_timer.start(0)

    def _do_update_res_label(self):
        lists = sum(1 for r in self.rows.values() if r.state == 'list')     # 列表卡片（B站 主页 / 收藏夹…）不算视频
        total = len(self.rows) - lists
        ok = sum(1 for r in self.rows.values() if r.state == 'ok')
        busy = sum(1 for r in self.rows.values() if r.state == 'parsing')
        busy += sum(1 for card in self.pan_cards.values() if shiboken6.isValid(card) and card.state == 'opening')
        busy += sum(1 for card in self.tg_cards.values() if shiboken6.isValid(card) and card.state == 'opening')
        bits = [f'{ok} / {total} 个视频' if total else '', f'{lists} 个列表' if lists else '',
                f'{len(self.pan_cards)} 个网盘分享' if self.pan_cards else '',
                f'{len(self.tg_cards)} 个 Telegram 对话' if self.tg_cards else '']
        if self.sniff_card is not None or self._ss.auto_cards:  # [stream-sniffer]
            bits.append('网页嗅探')
        txt = ' · '.join(b for b in bits if b)
        if busy:
            txt += f' · 正在解析 {busy} 个'
        self.res_label.set_full_text(txt)
        failed = sum(map(len, self._failed_cards()))
        self.retry_btn.setText(f'重试失败的 {failed} 个')
        self.retry_btn.setVisible(failed > 1)
        self.side_spark.set_busy(busy > 0)
        self._update_parse_mode()

    # ------------------------------------------------------------ 封面
    def _on_thumb_loaded(self, url):
        pm = self.thumbs.get(url)
        for row in self.rows.values():
            if row.state == 'ok' and row.cover_url == url and row.cover is not None and shiboken6.isValid(row.cover):
                if pm:
                    row.cover.set_pixmap(pm)
                else:
                    row.cover.set_placeholder(row.video.platform)
        for tv in self.task_views.values():
            if shiboken6.isValid(tv) and tv.cover is not None and tv.cover_url == url and pm:
                tv.cover.set_pixmap(pm)
        for title, out_dir in self._pending_cover_saves.pop(url, []):
            self._write_cover(url, title, out_dir)

    def _preview_cover(self, token):
        row = self.rows.get(token)
        if not row or not row.video:
            return
        data = self.thumbs.raw_data(row.cover_url)
        if not data:
            return
        dlg = CoverDialog(data, row.video.title, self.settings.download_dir, self)
        if dlg.exec() and dlg.saved_path:
            self._cover_saved(dlg.saved_path)

    def _save_cover(self, token):
        row = self.rows.get(token)
        if not row or not row.cover_url:
            return
        url = row.cover_url
        if self.thumbs.has_raw(url):
            self._write_cover(url, row.video.title, self.settings.download_dir)
        elif url in self.thumbs.failed:
            self.notify('封面加载失败，无法保存', 'error')
        else:
            self._pending_cover_saves.setdefault(url, []).append((row.video.title, self.settings.download_dir))
            self.thumbs.request(url, row.video.info.get('webpage_url') or row.url)
            self.notify('正在获取封面…')

    def _write_cover(self, url, title, out_dir):
        data = self.thumbs.raw_data(url)
        if not data:
            self.notify('封面加载失败，无法保存', 'error')
            return
        try:
            self._cover_saved(save_cover_bytes(data, out_dir, title))
        except OSError as e:
            self.notify(f'保存封面失败：{e}', 'error')

    def _cover_saved(self, path):
        self.notify(f'封面已保存：{os.path.basename(path)}', 'ok')
        self._append_log('info', f'封面已保存 {path}')

    # ------------------------------------------------------------ 清晰度预设
    def _apply_preset(self, row):
        preset = self._preset_value()
        combo = row.combo
        if combo is None or combo.count() == 0:
            return
        opts = [combo.itemData(i) for i in range(combo.count())]
        opts = [o for o in opts if o is not None]
        idx = 0
        if opts and opts[0].convert == 'gif':         # X 的动图：默认就是存成 GIF，和清晰度预设无关
            pass
        elif preset == 'mp3':
            idx = next((i for i, o in enumerate(opts) if o.convert == 'mp3'), 0)
        elif preset == 'audio':
            # 音质最好的：无损 > 合并视频用的那条主音轨（音质最好的普通音轨）> 第一条音频
            idx = next((i for i, o in enumerate(opts) if o.kind == 'audio' and o.convert == 'flac'), None)
            if idx is None:
                idx = next((i for i, o in enumerate(opts) if o.kind == 'audio' and o.tag == '音频'), None)
            if idx is None:
                idx = next((i for i, o in enumerate(opts) if o.kind == 'audio'), 0)
        elif isinstance(preset, int):
            videos = [(i, o) for i, o in enumerate(opts) if o.kind == 'video']
            fit = [(i, o) for i, o in videos if o.res and o.res <= preset]
            if fit:
                idx = fit[0][0]
            elif videos:
                idx = videos[-1][0]
        combo.setCurrentIndex(idx)

    def _apply_preset_all(self):
        """换了「清晰度」预设：所有卡片都按新的预设选（之前手动选的不再保留）。"""
        for row in self.rows.values():
            row.picked = None
            if row.state == 'ok':
                self._apply_preset(row)

    # ------------------------------------------------------------ 下载
    def _download_row(self, token, quiet=False):
        row = self.rows.get(token)
        if not row or row.state != 'ok' or row.combo is None:
            return False
        option = row.combo.currentData()
        if option is None:
            return False
        # 同一个视频：用「网站 + id」认（不同网站的 id 可能一样）；只下载其中一段的任务不算（整段还是可以下）
        key = video_key(row.video.info)
        pick = row.pick if option.kind == 'gallery' else None      # 图文：只下勾选的几张
        for t in self.manager.tasks:
            if video_key(t.video.info) == key and t.option.selection == option.selection and not t.section and \
                    t.pick == pick and t.status in (core.QUEUED, core.RUNNING, core.MERGING, core.PAUSED):
                if not quiet:
                    self.notify('这场直播已经在录了' if t.live else '这个视频的该清晰度已经在下载列表里了')
                return False
        overwrite = False
        # 「全部下载」时用后台查好的记录（几百张卡片逐个查数据库、看文件在不在会卡住界面）；单独点「下载」时现查
        hist = row.hist if quiet else self._history_of(row.video)
        # 图文只选了几张：已经有的那几张会自动跳过（不覆盖），不用问
        # 直播每次录的都不一样：以前录过也照样录
        live = bool(row.video.info.get('is_live'))
        done_before = [h for h in hist if h['quality'] == option.tag and h['exists']] if not pick and not live else []
        if done_before and quiet:
            return False
        if done_before:
            again = self._ask_again(row, option, option.tag, done_before)
            if again is None:
                return False
            overwrite = again
        task = core.DownloadTask(row.video, option, self.settings.download_dir, save_cover=self.settings.save_cover)
        task.cloud = self.cloud_wanted()
        task.cloud_account = self.cloud_account() if task.cloud else ''
        task.overwrite = overwrite
        task.save_subs = self.settings.save_subs
        task.save_danmaku = self.settings.save_danmaku
        task.pick = pick
        self.task_row[task.id] = token
        self.manager.add(task)
        if not quiet:
            self._flash_download_button(token)
            if live:
                self.notify('开始录直播了。想停的时候点「结束录制」（方块按钮），录到的会存成 MP4', 'ok')
        return True

    def _ask_again(self, row, option, tag, recs):
        """要下的这个清晰度 / 这一段下载过了（recs：还在的那几个文件），问要不要再下。
        返回 True = 重新下载（普通视频另存），False = 不用问、直接下，None = 不下了"""
        if not will_burn(self.settings, row.video.info, option):
            # 以前下的是弹幕版，现在关掉了弹幕、要原视频：不算下载过，直接下
            recs = [h for h in recs if not os.path.splitext(h['filepath'])[0].endswith(core.BURNED_MARK)]
        if not recs:
            return False
        when = datetime.datetime.fromtimestamp(recs[0]['ts']).strftime('%m-%d %H:%M')
        choice = ui.ask(self, f'「{tag.replace("] [", " · ")}」已经下载过了',
                        f'{when} 下载的：{os.path.basename(recs[0]["filepath"])}',
                        (('取消', None, ''), ('重新下载', 'again', ''), ('打开已有文件', 'open', 'primary')), width=520)
        if choice == 'open':
            os.startfile(recs[0]['filepath'])
        return True if choice == 'again' else None

    def _download_section(self, token):
        row = self.rows.get(token)
        if not row or row.state != 'ok':
            return
        dlg = SectionDialog(row.video, self)
        if row.combo is not None and row.combo.currentData() is not None:
            # 仅音频预设过滤了卡片选项，片段窗口仍包含完整列表。
            selected = row.combo.currentData().selection
            index = next((i for i, o in enumerate(row.video.options) if o.selection == selected), None)
            if index is None:
                return
            dlg.set_quality(index)
        if not dlg.exec():
            return
        task = core.DownloadTask(row.video, dlg.option, self.settings.download_dir, save_cover=self.settings.save_cover)
        task.cloud = self.cloud_wanted()
        task.cloud_account = self.cloud_account() if task.cloud else ''
        task.section, task.precise = dlg.section, dlg.precise
        task.save_subs = False
        task.save_danmaku = self.settings.save_danmaku
        key = video_key(row.video.info)
        if any(t.tag == task.tag and t.option.format == task.option.format and video_key(t.video.info) == key and
               t.status in (core.QUEUED, core.RUNNING, core.MERGING, core.PAUSED) for t in self.manager.tasks):
            self.notify('这一段已经在下载列表里了')
            return
        again = self._ask_again(row, task.option, task.tag,
                                [h for h in self._history_of(row.video) if h['quality'] == task.tag and h['exists']])
        if again is None:
            return
        task.overwrite = again
        self.task_row[task.id] = token
        self.manager.add(task)
        self.notify('已加入片段下载', 'ok')

    def _flash_download_button(self, token):
        """点击「下载」后按钮立即变成绿色「已加入」，1.2 秒后恢复。"""
        row = self.rows.get(token)
        btn = row.dl_btn if row else None
        if btn is None or not shiboken6.isValid(btn):
            return
        live = row.video is not None and bool(row.video.info.get('is_live'))
        btn.setText('已加入')
        set_btn_icon(btn, 'check', 'on_primary')
        restyle(btn, 'done')

        def revert():
            if shiboken6.isValid(btn):
                btn.setText('录制' if live else '下载')
                set_btn_icon(btn, 'record' if live else 'download', 'on_primary')
                restyle(btn, 'primary')
        QTimer.singleShot(1200, revert)

    def _download_all(self):
        n = skipped = 0
        for token, row in list(self.rows.items()):
            if self._download_row(token, quiet=True):
                n += 1
            elif row.state == 'ok' and row.combo is not None and row.combo.currentData() is not None and any(
                    h['quality'] == row.combo.currentData().tag and h['exists'] for h in row.hist):
                skipped += 1
        # 网盘分享：还没下载过、不需要先登录的，按卡片里勾选的文件下载
        for card in list(self.pan_cards.values()):
            if shiboken6.isValid(card) and card.state == 'list' and card.tree is not None and not card.adding                     and not (card.result or {}).get('downloadNote') and card.lines.count() == 0 and card.tree.picked():
                card.download()
                n += 1
        # Telegram 频道：按卡片里勾选的文件下载（已经点过下载的不重复）
        for card in list(self.tg_cards.values()):
            if shiboken6.isValid(card) and card.state == 'list' and not card.adding and card.lines.count() == 0 \
                    and card.picked():
                card.download()
                n += 1
        if n:
            msg = f'已添加 {n} 个下载任务' + (f'，跳过 {skipped} 个已下载过的' if skipped else '')
        else:
            msg = f'这 {skipped} 个视频都已经下载过了（单独点「下载」可以重新下载）' if skipped else '没有可下载的结果'
        self.notify(msg, 'ok' if n else 'info')

    # ------------------------------------------------------------ 右键菜单
    def open_comments(self, url, title='', count=0):
        """「抓取评论」窗口（不挡主界面；同一个视频已经开着就把它提到前面）"""
        from .comment_ui import CommentDialog
        jobs = self.__dict__.setdefault('_comment_dialogs', [])
        jobs[:] = [d for d in jobs if shiboken6.isValid(d) and (d.isVisible() or d.running)]
        for d in jobs:
            if d.url == url and d.isVisible():
                d.raise_()
                d.activateWindow()
                return
        dlg = CommentDialog(self, url, title, count)
        dlg.setAttribute(Qt.WA_DeleteOnClose, False)
        jobs.append(dlg)
        dlg.show()

    def _copy_direct(self, token):
        row = self.rows.get(token)
        if not row or row.state != 'ok' or row.combo is None:
            return
        video, option = row.video, row.combo.currentData()
        self._direct_request += 1
        serial = self._direct_request
        self.notify('正在核对公开直链…')

        def done(url):
            if self._direct_request != serial or self.rows.get(token) is not row or row.video is not video:
                return
            if row.state != 'ok' or row.combo is None or row.combo.currentData() is not option:
                return
            if not url:
                self.notify('无法确认这个地址能直接下载，未复制')
                return
            QGuiApplication.clipboard().setText(url)
            self.notify('已复制当前清晰度的下载直链')

        def work():
            url = direct_media.verify(video.info, option)
            if shiboken6.isValid(self.bridge):
                self.bridge.ui_call.emit(lambda: done(url))
        threading.Thread(target=work, daemon=True).start()

    def _result_menu(self, token, pos):
        row = self.rows.get(token)
        if not row:
            return
        m = ui.popup_menu(self)
        ic = lambda name: icons.icon(name, c('text2'))   # noqa: E731
        if row.state == 'ok':
            gallery, live = core.is_gallery(row.video.info), bool(row.video.info.get('is_live'))
            m.addAction(ic('record' if live else 'download'), '录制' if live else '下载', lambda: self._download_row(token))
            if not gallery and not live:
                m.addAction(ic('scissors'), '下载片段…', lambda: self._download_section(token))
                if row.combo is not None and direct_media.candidate(row.video.info, row.combo.currentData()):
                    m.addAction(ic('copy'), '复制下载直链', lambda: self._copy_direct(token))
            if row.cover_url and not gallery:
                m.addAction(ic('image'), '保存封面', lambda: self._save_cover(token))
                if self.thumbs.has_raw(row.cover_url):
                    m.addAction(ic('search'), '预览封面', lambda: self._preview_cover(token))
            cm_url = row.video.info.get('webpage_url') or row.url
            if comments.supported(cm_url):
                v = row.video
                m.addAction(ic('chat'), '抓取评论…', lambda: self.open_comments(cm_url, v.title, v.info.get('comment_count') or 0))
            m.addSeparator()
        if row.state == 'list':
            m.addAction(ic('list'), '选择视频…', lambda: self._open_list(token))
            m.addSeparator()
        m.addAction(ic('refresh'), '重新解析', lambda: self._start_parse(token))
        m.addAction(ic('copy'), '复制链接', lambda: QGuiApplication.clipboard().setText(row.url))
        m.addAction(ic('external'), '在浏览器中打开', lambda: QDesktopServices.openUrl(QUrl(row.url)))
        if row.extra is None and row.state != 'list':
            m.addAction(ic('globe'), '从网页里找视频', lambda: self.sniff_start(row.url))
        if row.state == 'error':
            m.addAction(ic('copy'), '复制错误信息', lambda: QGuiApplication.clipboard().setText(logsafe.redact(row.error_raw or row.error)))
        m.addSeparator()
        m.addAction(ic('x'), '移除', lambda: self._remove_result(token))
        m.exec(pos)
