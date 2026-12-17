"""侧栏、分区树、最近记录和账号菜单。"""
import os
import time
from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import QFrame, QHBoxLayout, QVBoxLayout
from . import APP_NAME, avatar, icons, ui
from .history import PAN, VIDEO
from .theme import c
from .titlebar import TITLE_H
from .ui import IconButton, NavItem, Spark, sync_layout
from .widgets import ElidedLabel
from .fmt import fmt_ago
from .ui_kit import label, clear_widget, scroll_area
from .sidebar_widgets import AccountButton


class SidebarMixin:
    # 侧边栏 ----------------------------------------------------------
    def _build_sidebar(self):
        sb = QFrame()
        sb.setObjectName('sidebar')
        self.sidebar = sb
        v = QVBoxLayout(sb)
        # 右边不留边距：中间的滚动区一直伸到侧边栏右边缘，滚动条就在最右边那 10px 里（和 Claude 一样）；
        # 最上面一行、左下角的头像各自在右边留 10px。最上面一行放在标题栏那一行（TITLE_H）的正中
        v.setContentsMargins(10, (TITLE_H - 32) // 2, 0, 10)
        v.setSpacing(0)
        top = QHBoxLayout()
        top.setContentsMargins(6, 0, 10, 0)
        top.setSpacing(8)
        self.side_spark = Spark(24)
        self.brand = ElidedLabel(APP_NAME, 'brandName')      # 侧边栏窄、字号大时显示省略号，不被硬切掉
        self.collapse_btn = IconButton('sidebar', '收起侧边栏', size=32, icon_size=18)
        self.collapse_btn.clicked.connect(lambda: self._set_collapsed(not self.settings.sidebar_collapsed, save=True))
        top.addWidget(self.side_spark)
        top.addWidget(self.brand, 1)
        top.addStretch(0)                 # 收起时（名字隐藏）按钮仍靠右
        top.addWidget(self.collapse_btn)
        self.side_top = top
        v.addLayout(top)
        v.addSpacing(10)
        # 「解析新链接 / 搜索 / 下载 / 历史记录」和下面的分区、最近下载在同一个滚动区里，一起滚（和 Claude 侧边栏一样）
        side = clear_widget()
        sl = QVBoxLayout(side)
        sl.setContentsMargins(0, 0, 0, 0)
        sl.setSpacing(0)
        nav = clear_widget()
        nl = QVBoxLayout(nav)
        nl.setContentsMargins(0, 0, 0, 0)
        nl.setSpacing(2)
        sl.addWidget(nav)
        self.nav_new = NavItem('解析新链接', special=True)
        self.nav_new.setCheckable(True)
        self.nav_new.clicked.connect(self._new_parse)
        self.nav_search = NavItem('搜索', 'search')       # 和 Claude 一样放在「新建」下面
        self.nav_search.setCheckable(False)
        self.nav_search.setToolTip('搜索下载记录和分区（Ctrl+K）')
        self.nav_search.clicked.connect(self._open_search)
        self.nav_tasks = NavItem('下载', 'download')
        self.nav_tasks.clicked.connect(lambda: self._go('tasks'))
        self.nav_hist = NavItem('历史记录', 'clock')
        self.nav_hist.clicked.connect(lambda: self._show_section(None))
        self.nav_sniffer = NavItem('资源嗅探', 'globe')  # [stream-sniffer]
        self.nav_sniffer.clicked.connect(lambda: self._go('sniffer'))  # [stream-sniffer]
        self.navs = {'parse': self.nav_new, 'tasks': self.nav_tasks, 'history': self.nav_hist, 'sniffer': self.nav_sniffer}  # [stream-sniffer]
        for n in (self.nav_new, self.nav_search, self.nav_sniffer, self.nav_tasks, self.nav_hist):  # [stream-sniffer]
            nl.addWidget(n)
        # 分区 + 最近下载（侧边栏收起时整块藏起来）
        self.side_lists = clear_widget()
        sl.addWidget(self.side_lists)
        sl.addStretch(1)
        side_lists = self.side_lists
        sl = QVBoxLayout(side_lists)
        sl.setContentsMargins(0, 14, 0, 4)
        sl.setSpacing(1)
        extra = self.settings.extra
        self.sec_headers, self.sec_boxes = {}, {}
        for kind, title, key in ((VIDEO, '视频分区', 'sections_open'), (PAN, '网盘分区', 'pan_sections_open')):
            head = ui.SideHeader(title, extra.get(key, True), '新建' + title)
            head.toggled_open.connect(lambda on, k=key: self._toggle_side(k, on))
            head.plus.clicked.connect(lambda _=False, k=kind: self._new_section(kind=k))
            head.setContextMenuPolicy(Qt.CustomContextMenu)
            head.customContextMenuRequested.connect(lambda pos, k=kind, h=head: self._side_header_menu(k, h.mapToGlobal(pos)))
            sl.addWidget(head)
            sec = clear_widget()
            box = QVBoxLayout(sec)
            box.setContentsMargins(0, 0, 0, 0)
            box.setSpacing(1)
            sl.addWidget(sec)
            sl.addSpacing(10)
            self.sec_headers[kind], self.sec_boxes[kind] = head, box
        self.recent_header = ui.SideHeader('最近下载', extra.get('recents_open', True))
        self.recent_header.toggled_open.connect(lambda on: self._toggle_side('recents_open', on))
        sl.addWidget(self.recent_header)
        rc = clear_widget()
        self.recent_box = QVBoxLayout(rc)
        self.recent_box.setContentsMargins(0, 0, 0, 0)
        self.recent_box.setSpacing(1)
        sl.addWidget(rc)
        self.expanded_sections = set()
        self.side_scroll = scroll_area(side, bar='fluent')
        v.addWidget(self.side_scroll, 1)
        foot = QVBoxLayout()
        foot.setContentsMargins(0, 0, 10, 0)
        foot.setSpacing(0)
        foot.addSpacing(6)
        from .update_ui import UpdateHint
        self.update_hint = UpdateHint()          # 「新版本 x.y.z · 查看」：查到新版本才出现
        self.update_hint.clicked.connect(lambda: self.show_update())
        self.update_hint.hide()
        foot.addWidget(self.update_hint)
        foot.addSpacing(4)
        self.account = AccountButton()
        self.account.clicked.connect(self._account_menu)
        foot.addWidget(self.account)
        v.addLayout(foot)
        self._update_account()
        return sb

    def side_width(self):
        """展开时侧边栏的宽度：默认 260，拖分界线改（记在设置里）。调大侧边栏字号不再自动变宽"""
        try:
            w = int(self.settings.extra.get('sidebar_width') or self.SIDE_W)
        except (TypeError, ValueError):
            w = self.SIDE_W
        return max(self.SIDE_MIN, min(self.SIDE_MAX, w))

    def set_side_width(self, w, save=False):
        w = max(self.SIDE_MIN, min(self.SIDE_MAX, min(int(w), self.width() // 2)))
        self.settings.extra['sidebar_width'] = w
        if not self.settings.sidebar_collapsed:
            self.sidebar.setFixedWidth(w)
            self.side_grip.place()
        if save:
            self._save_settings()

    def _set_collapsed(self, on, save=False):
        self.settings.sidebar_collapsed = on
        self.sidebar.setFixedWidth(ui.side_h(60) if on else self.side_width())
        if getattr(self, 'side_grip', None) is not None:
            self.side_grip.setVisible(not on)
            self.side_grip.place()
        for w in (self.brand, self.side_spark, self.side_lists):
            w.setVisible(not on)
        self.side_top.setContentsMargins(0 if on else 6, 0, 10, 0)
        for n in (*self.navs.values(), self.nav_search):
            n.set_collapsed(on)
        self.account.set_collapsed(on)
        self.update_hint.set_collapsed(on)
        self.collapse_btn.setToolTip('展开侧边栏' if on else '收起侧边栏')
        if save:
            self._save_settings()

    def _toggle_side(self, key, on):
        self.settings.extra[key] = on
        self._save_settings()
        self._refresh_sidebar()

    def _record_row(self, h, height=32):
        n = NavItem(h['title'] or h['url'], height=height, font_px=13)
        n.setCheckable(False)
        n.setToolTip(ui.plain_tip(f'{h["title"]}\n{(h["quality"] or "").replace("] [", " · ")} · {fmt_ago(h["ts"])}'))
        n.clicked.connect(lambda _=False, rec=h: self._open_recent(rec))
        n.setContextMenuPolicy(Qt.CustomContextMenu)
        n.customContextMenuRequested.connect(lambda pos, rec=h, w=n: self._item_menu(rec, w.mapToGlobal(pos)))
        self.cloud_watch_record(h['id'], n, n.set_badge)       # 上传到谷歌云盘时显示进度
        return n

    def _refresh_sidebar(self, delay=0):
        """刷新侧边栏的「分区」和「最近下载」（像 Claude 侧边栏的项目和最近对话）。
        delay 毫秒后才真正去查，期间再来的刷新合并成一次：一批任务同时完成时只刷新一次，不会闪。"""
        left = self._side_timer.remainingTime() if self._side_timer.isActive() else None
        if left is None or delay < left:
            self._side_timer.start(delay)

    def _load_sidebar(self):
        """数据库在后台线程里查，查完交给 _apply_sidebar 增量更新。"""
        if not self.history:
            return
        self._side_gen += 1
        gen = self._side_gen
        opened = {kind: head.open for kind, head in self.sec_headers.items()}
        expanded = set(self.expanded_sections)
        recents_open = self.recent_header.open
        h = self.history

        def work():
            secs = h.sections()
            trees = {}
            for sec in secs:
                if sec['id'] in expanded and opened.get(sec['kind']):
                    trees[sec['id']] = (h.recent('', limit=5, section=sec['id']) if sec['kind'] == VIDEO
                                        else h.parses('', limit=8, section=sec['id']))
            recents = h.recent('', limit=16, kind=VIDEO) if recents_open else []
            more = recents_open and h.count(kind=VIDEO) > len(recents)
            return secs, trees, recents, more

        def done(res):
            if gen == self._side_gen:          # 后面又触发了新的刷新：这次的结果已经过时
                self._apply_sidebar(*res, opened, recents_open)
        self._bg(work, done, '读取侧边栏')

    def _apply_sidebar(self, secs, trees, recents, more, opened, recents_open):
        """只增删改变化的条目（见 sync_layout），滚动位置保持不动。"""
        self.sections = {s['id']: s for s in secs}
        vbar = self.side_scroll.verticalScrollBar()
        pos = vbar.value()
        for kind, box in self.sec_boxes.items():
            desired = []
            for sec in secs:
                if sec['kind'] != kind or not opened.get(kind) or sec.get('hidden'):
                    continue
                desired.append((('sec', sec['id']), (sec['name'], sec['icon'], sec['count'], sec['builtin']),
                                lambda sec=sec: self._section_item(sec), None))
                if sec['id'] in trees:
                    kids = self._tree_items(sec, trees[sec['id']])
                    desired.append((('tree', sec['id']), tuple((k, sig) for k, sig, _make, _upd in kids),
                                    lambda kids=kids: self._tree_box(kids),
                                    lambda w, kids=kids: sync_layout(w.layout(), kids)))
            sync_layout(box, desired)
        desired = [(('rec', h['id']), self._rec_sig(h), lambda h=h: self._record_row(h), None) for h in recents]
        if recents_open and not recents:
            if ui.tips_on():
                desired.append((('empty',), 0, self._recent_empty, None))
        elif more:
            desired.append((('more',), 0, self._recent_more, None))
        sync_layout(self.recent_box, desired)
        if vbar.value() != pos:
            QTimer.singleShot(0, lambda: vbar.setValue(min(pos, vbar.maximum())))

    @staticmethod
    def _rec_sig(h):
        return (h['title'], h['quality'], h['filepath'], h.get('section_id'))

    def _section_item(self, s):
        unit = '个下载好的视频' if s['kind'] == VIDEO else '个网盘分享（点开后点一下就重新解析）'
        n = NavItem(s['name'], s['icon'], height=34, font_px=14)
        n.setCheckable(False)
        n.set_trailing(str(s['count']) if s['count'] else '')
        n.setToolTip(ui.plain_tip(f'{s["name"]}：{s["count"]} {unit}\n点击展开 / 收起，右键可以' +
                     ('改名' if s['builtin'] else '编辑或删除')))
        n.clicked.connect(lambda _=False, sid=s['id']: self._toggle_section(sid))
        n.setContextMenuPolicy(Qt.CustomContextMenu)
        n.customContextMenuRequested.connect(lambda pos, sec=s, w=n: self._section_menu(sec, w.mapToGlobal(pos)))
        return n

    def _tree_items(self, s, recs):
        """展开的分区里的条目（最近几条 + 「查看全部」），格式同 sync_layout 的 desired。"""
        if s['kind'] == VIDEO:
            kids = [(('rec', h['id']), self._rec_sig(h), lambda h=h: self._record_row(h, 30), None) for h in recs]
        else:
            kids = [(('parse', r['id']), (r['title'], r['url']), lambda r=r: self._parse_side_row(r, 30), None)
                    for r in recs]
        if s['count'] or ui.tips_on():      # 空分区里的占位文字是说明：关掉「显示功能说明」后不显示
            kids.append((('more',), (s['count'],), lambda s=s: self._section_more(s), None))
        return kids

    def _tree_box(self, kids):
        tree = ui.TreeBox()
        tv = QVBoxLayout(tree)
        tv.setContentsMargins(30, 0, 0, 4)
        tv.setSpacing(0)
        sync_layout(tv, kids)
        return tree

    def _section_more(self, s):
        more = NavItem(f'查看全部（{s["count"]}）' if s['count'] else
                       ('还没有视频，右键视频可以移进来' if s['kind'] == VIDEO else '解析过的网盘分享会放进来'),
                       height=30, font_px=13)
        more.setCheckable(False)
        more.muted = True
        if not s['count']:
            more.setToolTip('在历史记录、最近下载或解析结果里右键视频，选「移至分区」，就会放进这个分区'
                            if s['kind'] == VIDEO else
                            '网盘分享解析后会自动放进对应网盘的分区；也可以在历史记录里右键一条记录，选「移至分区」')
        more.clicked.connect(lambda _=False, sid=s['id']: self._show_section(sid))
        return more

    def _recent_empty(self):
        empty = label('下载好的视频会出现在这里', 'meta')
        empty.setContentsMargins(10, 4, 0, 0)
        return empty

    def _recent_more(self):
        more = NavItem('查看全部下载好的视频', height=30, font_px=13)
        more.setCheckable(False)
        more.muted = True
        more.clicked.connect(self._show_downloads)
        return more

    def _parse_side_row(self, rec, height=32):
        """侧边栏里的一条解析记录（网盘分区）：点一下重新解析。"""
        n = NavItem(rec['title'] or rec['url'], height=height, font_px=13)
        n.setCheckable(False)
        n.setToolTip(ui.plain_tip(f'{rec["title"]}\n{rec["url"]}\n{rec["info"] or ""} · {fmt_ago(rec["ts"])}\n点击重新解析'))
        n.clicked.connect(lambda _=False, r=rec: self._reparse_record(r))
        n.setContextMenuPolicy(Qt.CustomContextMenu)
        n.customContextMenuRequested.connect(lambda pos, r=rec, w=n: self._parse_menu(r, w.mapToGlobal(pos)))
        return n

    def _toggle_section(self, sid):
        self.expanded_sections ^= {sid}
        self._refresh_sidebar()

    def _open_recent(self, h):
        if h['filepath'] and os.path.exists(h['filepath']):
            os.startfile(h['filepath'])
        else:
            self.notify('文件已被移动或删除，可以右键「重新解析」再下载一次', 'error')

    def _update_account(self):
        info = self.bili_account
        nick = (self.settings.nickname or '').strip()
        self.account.avatar.set_image(avatar.image())
        if info and not info.get('expired') and info.get('name'):
            vip = info.get('vip_label') or ('大会员' if info.get('vip') else '非大会员')
            self.account.set_info(info['name'], f'B站 · {vip}', info['name'])
        elif info and info.get('expired'):
            self.account.set_info(nick or 'B站登录已失效', '点这里重新扫码登录', nick)
        elif info and info.get('offline'):
            self.account.set_info(nick or 'B站 · 已登录', '连不上 B站，稍后自动重试', nick)
        else:
            self.account.set_info(nick or APP_NAME, '未登录 B站 · 设置与更多', nick)
        if hasattr(self, 'bili_chip'):
            logged = info and not info.get('expired')
            self.bili_chip.setText(f'B站 · {info.get("name") or "已登录"}' if logged else 'B站扫码登录')

    def _account_menu(self):
        # 菜单开着时再点一下头像框：那次点击先把菜单关掉了，这里就不要再打开（再点一次 = 收起）
        if time.monotonic() - getattr(self, '_account_menu_closed', 0) < 0.3:
            return
        m = ui.popup_menu(self)
        m.aboutToHide.connect(lambda: setattr(self, '_account_menu_closed', time.monotonic()))
        info = self.bili_account
        logged = info and not info.get('expired')
        head = m.addAction(f'B站 · {info.get("name") or "已登录"}' if logged else '未登录 B站')
        head.setEnabled(False)
        m.addSeparator()
        m.addAction(icons.icon('user', c('text2')), '更换头像…' if avatar.exists() else '设置头像…',
                    self._change_avatar)
        a = m.addAction(icons.icon('settings', c('text2')), '设置', self._open_settings)
        a.setShortcut(QKeySequence('Ctrl+,'))
        a.setShortcutVisibleInContextMenu(True)
        if logged:
            m.addAction(icons.icon('star', c('text2')), '我的 B站 收藏夹…', self._bili_favorites)
            m.addAction(icons.icon('tv', c('text2')), '重新扫码登录 B站', lambda: self._bili_login(True))
            m.addAction(icons.icon('log_out', c('text2')), '退出 B站登录', self._bili_logout)
        else:
            m.addAction(icons.icon('tv', c('text2')), 'B站长效登录（电视端扫码，约 180 天）', lambda: self._bili_login(True))
            m.addAction(icons.icon('tv', c('text2')), 'B站网页扫码登录（约 7 天）', lambda: self._bili_login(False))
        m.addAction(icons.icon('user', c('text2')), '网盘账号…', lambda: self._open_settings('network'))
        m.addAction(icons.icon('cube', c('text2')), '检查解析内核更新', lambda: self._open_settings('core'))
        m.addAction(icons.icon('file_text', c('text2')), '查看日志', lambda: self._go('log'))
        m.addAction(icons.icon('folder', c('text2')), '打开下载文件夹', self._open_dir)
        m.addSeparator()
        m.addAction(icons.icon('help', c('text2')), '新手帮助', lambda: self._open_settings('help'))
        m.addAction(icons.icon('info', c('text2')), '关于', lambda: self._open_settings('about'))
        m.addSeparator()
        m.addAction(icons.icon('log_out', c('text2')), '退出程序', self._quit)
        hint = m.sizeHint()
        m.exec(self.account.mapToGlobal(QPoint(0, -hint.height() - 6)))

    def _change_avatar(self):
        if avatar.change(self):
            self.setting_changed('avatar')
