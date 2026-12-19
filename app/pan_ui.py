"""网盘部分的界面：解析页里的分享卡片、下载页里的批次卡片、扫码登录、验证码，以及主窗口里和网盘有关的逻辑（PanMixin）。

一个分享 = 解析页里一张卡片（打开分享 → 需要时输入提取码 → 勾选文件 → 下载）；打开成功就记一条解析记录
（历史记录页 + 网盘分区，点一下重新解析）——下载下来的网盘文件常被移走、解压，所以不记下载后的文件。
每点一次「下载」= 一个批次（网盘引擎里的一批任务），在卡片下方和「下载」页显示进度。
"""
import base64
import logging
import os
import subprocess

import shiboken6
from PySide6.QtCore import QPoint, QRectF, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QGuiApplication, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QPushButton, QSizePolicy, QSystemTrayIcon, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from .ui_kit import label as _label, clear_widget as _clear
from . import icons, theme, ui
from .folder_dialog import TextDialog
from .history import PAN
from .pan import (
    BROWSER_LOGIN, COMPLETED, FAILED, LOGIN_PROVIDERS, PAUSED, PROVIDERS, QUEUED, RUNNING, Batch, Engine, fmt_bytes, human_eta,
    error_code, needs_login, now,
)
from .theme import c
from .ui import Card, HLine, IconButton, PlatformTag, ProgressLine, SelectButton, Spark
from .widgets import ElidedLabel

log = logging.getLogger(__name__)

LOGOS = {'baidu': 'brand_baidupan', 'quark': 'brand_quark', 'pan123': 'brand_123pan', 'mega': 'brand_mega',
         'pikpak': 'brand_pikpak', 'torrent': 'magnet',
         'telegram': 'brand_telegram'}

STAGE_PROVIDERS = ('baidu', 'quark', 'pikpak')     # 下载前可能要先临时转存到自己网盘的


def _repeat_download(card, duplicate):
    """确认只针对引擎刚才核对过的一批；清卡、换选择或迟到的确认都不能直接开新任务。"""
    if not shiboken6.isValid(card) or not card.session:
        return
    session = card.session
    if ui.confirm(card.win, '这批文件已经加入下载列表',
                  '可以在「下载」页查看进度、继续或重试。再下一份会新建任务，原任务和文件都会保留。',
                  ok='再下一份') and shiboken6.isValid(card) and card.session == session:
        card.download(repeat=duplicate)


_EXT_ICONS = {}
for _icon, _exts in (('film', 'mp4 mkv avi mov wmv flv webm m4v ts rmvb rm mpg mpeg 3gp'),
                     ('music', 'mp3 flac wav aac m4a ogg wma ape opus'),
                     ('image', 'jpg jpeg png gif bmp webp heic tif tiff svg psd raw'),
                     ('cube', 'zip rar 7z tar gz bz2 xz iso exe msi apk dmg'),
                     ('book', 'pdf epub mobi azw3 djvu'),
                     ('code', 'py js ts go java c cpp h cs json xml html css sh bat')):
    for _e in _exts.split():
        _EXT_ICONS[_e] = _icon

TOKEN_HELP = {
    'pan123': ('在浏览器里登录 123云盘网页版，按 F12 打开开发者工具 → 应用（Application）→ 本地存储（Local Storage）→ '
               '选择 123pan 的网址 → 复制 authorToken 的值，粘贴到下面。', '粘贴 authorToken'),
    'baidu': ('在浏览器里登录百度网盘网页版，按 F12 打开开发者工具 → 应用（Application）→ Cookie → https://pan.baidu.com → '
              '复制 BDUSS 和 STOKEN 的值，按「BDUSS=…; STOKEN=…」的格式粘贴（只粘贴 BDUSS 的值也可以）。', 'BDUSS=…; STOKEN=…'),
    'quark': ('在浏览器里登录夸克网盘网页版，按 F12 打开开发者工具 → 网络（Network）→ 刷新页面后点任意一个发往 '
              'drive-pc.quark.cn 的请求 → 在请求头（Request Headers）里复制整段 Cookie，粘贴到下面。', '__pus=…; __puus=…; …'),
}


def file_icon(name, is_dir=False):
    if is_dir:
        return 'folder'
    ext = os.path.splitext(name)[1].lower().lstrip('.')
    return _EXT_ICONS.get(ext, 'file_text')


def reveal(path):
    """在资源管理器里显示文件（文件夹就直接打开）。"""
    if not path:
        return
    if os.path.isfile(path):
        subprocess.Popen(['explorer', '/select,', os.path.normpath(path)])
    elif os.path.isdir(path):
        os.startfile(path)
    else:
        parent = os.path.dirname(path)
        while parent and not os.path.isdir(parent) and os.path.dirname(parent) != parent:
            parent = os.path.dirname(parent)
        if parent and os.path.isdir(parent):
            os.startfile(parent)


def pixmap_from_data_uri(uri):
    pm = QPixmap()
    try:
        pm.loadFromData(base64.b64decode(uri.split(',', 1)[1]))
    except (IndexError, ValueError):
        pass
    return pm


def _button(text, slot=None, name='', tip='', icon=None):
    b = QPushButton(text)
    if name:
        b.setObjectName(name)
    if tip:
        b.setToolTip(tip)
    if icon:
        role = 'on_primary' if name == 'primary' else 'text2'
        b.setIcon(icons.icon(icon, c(role), 16))
        b._icon_name, b._icon_role = icon, role
    b.setCursor(Qt.PointingHandCursor)
    if slot:
        b.clicked.connect(slot)
    return b


# ---------------------------------------------------------------- 小部件

class ProviderTile(QWidget):
    """卡片左边的网盘「封面」：浅灰圆角底 + 网盘 logo（单色，跟着主题变）。打开分享时显示转动的星芒。"""

    def __init__(self, provider, w=176, h=99, radius=10, parent=None):
        super().__init__(parent)
        self.provider, self.radius = provider, radius
        self.setFixedSize(w, h)
        self.spark = None

    def set_busy(self, on):
        if on and self.spark is None:
            self.spark = Spark(36, self)
            self.spark.move((self.width() - 36) // 2, (self.height() - 36) // 2)
        if self.spark is not None:
            self.spark.set_busy(on)
            self.spark.setVisible(on)
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(QPen(c('border'), 1))
        p.setBrush(c('selected' if theme.is_dark() else 'subtle'))
        p.drawRoundedRect(r, self.radius, self.radius)
        if self.spark is not None and self.spark.isVisible():
            return
        s = min(self.height() * 0.42, 44)
        icons.paint(p, LOGOS.get(self.provider, 'folder'), QRectF((self.width() - s) / 2, (self.height() - s) / 2, s, s),
                    c('text3'))


class PanTree(QTreeWidget):
    """分享里的文件树：勾选文件 / 文件夹（勾文件夹 = 里面的全部文件），点开文件夹时才去读里面的内容。"""
    selection_changed = Signal()

    ENTRY, LOADED, LOADING = Qt.UserRole, Qt.UserRole + 1, Qt.UserRole + 2
    # 大文件夹读到一半（先显示了第一页）时，还没读出来的那些算不算勾选：最后一次这个文件夹整个勾上 / 取消时的状态
    REST = Qt.UserRole + 3

    def __init__(self, card):
        super().__init__()
        self.card = card
        self.setObjectName('panTree')
        self.setColumnCount(2)
        self.setHeaderHidden(True)
        self.setUniformRowHeights(True)
        self.setIndentation(18)
        self.setIconSize(QSize(16, 16))
        self.setSelectionMode(QTreeWidget.NoSelection)
        self.setFocusPolicy(Qt.NoFocus)
        self.setVerticalScrollMode(QTreeWidget.ScrollPerPixel)
        hd = self.header()
        hd.setStretchLastSection(False)
        hd.setSectionResizeMode(0, QHeaderView.Stretch)
        hd.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.itemExpanded.connect(self._expand)
        self.itemChanged.connect(self._on_changed)
        self._loading = {}          # 还没读完的文件夹 ID → 那一行（含后页失败、保留预览的）
        self.filter_text = ''       # 搜索中：只显示名字里有这几个字（小写）的
        self._auto_open = []        # 搜索时自动展开的文件夹（清空搜索时收回去）
        card.engine.list_progress.connect(self._on_list_progress)

    def _on_changed(self, item, col):
        if col == 0 and (item.data(0, self.LOADING) or (item.childCount() and not item.data(0, self.LOADED))):
            st = item.checkState(0)
            if st != Qt.PartiallyChecked and item.data(0, self.REST) != st:
                self.blockSignals(True)
                item.setData(0, self.REST, st)
                self.blockSignals(False)
        self.selection_changed.emit()

    def add_entries(self, parent, entries, state=Qt.Checked, quiet=False):
        self.blockSignals(True)
        for e in entries:
            it = QTreeWidgetItem([e['name'], '' if e.get('isDir') else fmt_bytes(e.get('size', -1))])
            it.setData(0, self.ENTRY, e)
            it.setToolTip(0, ui.plain_tip(e.get('path') or e['name']))
            flags = Qt.ItemIsEnabled | Qt.ItemIsUserCheckable
            if e.get('isDir'):
                flags |= Qt.ItemIsAutoTristate
                it.setChildIndicatorPolicy(QTreeWidgetItem.ShowIndicator)
            it.setFlags(flags)
            it.setCheckState(0, state)
            it.setIcon(0, icons.icon(file_icon(e['name'], e.get('isDir')), c('text3'), 16))
            it.setTextAlignment(1, int(Qt.AlignRight | Qt.AlignVCenter))
            it.setForeground(1, c('text3'))
            if parent is None:
                self.addTopLevelItem(it)
            else:
                parent.addChild(it)
        self.blockSignals(False)
        if quiet:
            return
        if self.filter_text:       # 搜索中又读出来新内容：重新过滤一遍
            self.apply_filter(self.filter_text)
        self.fit_height()          # 展开的文件夹读完后，列表跟着变高
        self.selection_changed.emit()

    def _expand(self, item):
        e = item.data(0, self.ENTRY)
        if not e or not e.get('isDir') or item.data(0, self.LOADED) or item.data(0, self.LOADING):
            return
        item.setData(0, self.LOADING, True)
        item.setText(1, '读取中…')
        self._loading[e['id']] = item

        def done(res, err, it=item):
            if not shiboken6.isValid(self) or not shiboken6.isValid(it) or it.treeWidget() is not self:
                return
            rest = it.data(0, self.REST)
            if rest is None:
                rest = Qt.Checked if it.checkState(0) == Qt.Checked else Qt.Unchecked
            self.blockSignals(True)
            it.setData(0, self.LOADING, False)
            if err and it.childCount():
                # 后页失败也保留用户已看见和取消勾选的条目，重试前不能当成整夹下载。
                it.setText(1, '未读完，重新展开重试')
                self.blockSignals(False)
                self.selection_changed.emit()
                self.card.win.notify(f'文件夹未读完，重新展开可重试：{err}', 'error')
                return
            self._loading.pop(e['id'], None)
            it.setText(1, '')
            self.blockSignals(False)
            if err:
                it.setExpanded(False)
                self.fit_height()
                self.selection_changed.emit()
                self.card.win.notify(f'读取文件夹失败：{err}', 'error')
                return
            it.setData(0, self.LOADED, True)
            # 只有完整结果仍以原来的第一页开头，才可沿用预览行和勾选。
            entries = res or []
            first = [it.child(i).data(0, self.ENTRY) for i in range(it.childCount())]
            if first != entries[:len(first)]:
                self.blockSignals(True)
                it.takeChildren()
                it.setCheckState(0, Qt.Unchecked)
                rest = Qt.Unchecked
                self.blockSignals(False)
                self._loading = {k: v for k, v in self._loading.items()
                                 if shiboken6.isValid(v) and v.treeWidget() is self}
                self.card.win.notify('文件夹内容有变化，请重新勾选这个文件夹里的文件', 'error')
            more = entries[it.childCount():]
            if more:
                self.add_entries(it, more, rest)
            elif not it.childCount():
                it.setChildIndicatorPolicy(QTreeWidgetItem.DontShowIndicator)
                it.setText(1, '空文件夹')
            else:
                self.selection_changed.emit()

        self.card.engine.call('listDir', {'sessionId': self.card.session, 'dirId': e['id']}, done)

    def _on_list_progress(self, d):
        """大文件夹（几千个文件）要分很多页读：第一页一到就先显示出来（可以先勾选、先点开里面的文件夹），
        之后在文件夹那一行显示读到了多少"""
        if d.get('sessionId') != self.card.session:
            return
        it = self._loading.get(d.get('dirId'))
        if it is None or not shiboken6.isValid(it) or not it.data(0, self.LOADING):
            return
        n, total = d.get('loaded') or 0, d.get('total') or 0
        self.blockSignals(True)
        it.setText(1, f'读取中 {n}/{total}' if total else f'读取中 {n} 项')
        self.blockSignals(False)
        first = d.get('entries') or []
        if first and not it.childCount():
            rest = Qt.Checked if it.checkState(0) == Qt.Checked else Qt.Unchecked
            self.blockSignals(True)
            it.setData(0, self.REST, rest)
            self.blockSignals(False)
            self.add_entries(it, first, rest)

    def loading_partly_picked(self):
        """有还没读完、又只勾了里面一部分的文件夹：要等读完才知道勾了哪些"""
        return any(shiboken6.isValid(it) and it.checkState(0) == Qt.PartiallyChecked for it in self._loading.values())

    def failed_preview_picked(self):
        return any(shiboken6.isValid(it) and not it.data(0, self.LOADING) and it.checkState(0) != Qt.Unchecked
                   for it in self._loading.values())

    def picked(self):
        """勾选的条目（文件夹整个勾上时只返回文件夹本身，由引擎展开）。"""
        out = []

        def walk(parent):
            for i in range(parent.childCount()):
                it = parent.child(i)
                st = it.checkState(0)
                if st == Qt.Checked:
                    out.append(it.data(0, self.ENTRY))
                elif st == Qt.PartiallyChecked:
                    walk(it)
        walk(self.invisibleRootItem())
        return [e for e in out if e]

    def picked_sizes(self):
        """勾选的文件各有多大（点开过的文件夹连里面的一起算），还有几个文件夹没读过、不知道里面多大。"""
        sizes, unknown = [], 0

        def walk(parent):
            nonlocal unknown
            for i in range(parent.childCount()):
                it = parent.child(i)
                if it.checkState(0) == Qt.Unchecked:
                    continue
                e = it.data(0, self.ENTRY) or {}
                if not e.get('isDir'):
                    sizes.append(max(0, e.get('size') or 0))
                    continue
                if not it.data(0, self.LOADED):
                    unknown += 1
                walk(it)
        walk(self.invisibleRootItem())
        return sizes, unknown

    def set_all(self, on):
        """全选 / 全不选；搜索时只管搜到的那些"""
        st = Qt.Checked if on else Qt.Unchecked
        self.blockSignals(True)
        if self.filter_text:
            for it in self.matches():
                it.setCheckState(0, st)
        else:
            for i in range(self.topLevelItemCount()):
                self.topLevelItem(i).setCheckState(0, st)
        self._sync_rest()
        self.blockSignals(False)
        self.selection_changed.emit()

    def all_checked(self):
        if self.filter_text:
            hits = self.matches()
            return bool(hits) and all(it.checkState(0) == Qt.Checked for it in hits)
        n = self.topLevelItemCount()
        return n > 0 and all(self.topLevelItem(i).checkState(0) == Qt.Checked for i in range(n))

    def _sync_rest(self, partial=None):
        """信号关着改了勾选时，补上正在读取的文件夹「还没读出来的那些算不算勾选」（见 REST）"""
        for it in self._loading.values():
            if shiboken6.isValid(it):
                st = it.checkState(0)
                if st != Qt.PartiallyChecked:
                    it.setData(0, self.REST, st)
                elif partial is not None:
                    it.setData(0, self.REST, partial)

    # ---- 搜索（网盘文件太多时按文件名找）

    def unloaded_dirs(self):
        """还没读过的文件夹 ID（每一层都找；正在读的文件夹里已经显示出来的也算）"""
        out = []

        def walk(parent):
            for i in range(parent.childCount()):
                it = parent.child(i)
                e = it.data(0, self.ENTRY) or {}
                if not e.get('isDir'):
                    continue
                if it.data(0, self.LOADED) or it.data(0, self.LOADING) or it.childCount():
                    walk(it)
                else:
                    out.append(e['id'])
        walk(self.invisibleRootItem())
        return out

    def fill(self, dirs):
        """把引擎 listTree 读出来的内容（文件夹 ID → 里面的条目）填进还没读过的文件夹，一层层往下"""
        def walk(parent):
            for i in range(parent.childCount()):
                it = parent.child(i)
                e = it.data(0, self.ENTRY) or {}
                if not e.get('isDir'):
                    continue
                if not it.data(0, self.LOADED) and not it.data(0, self.LOADING) and not it.childCount():
                    kids = dirs.get(e.get('id'))
                    if kids is None:
                        continue
                    st = Qt.Checked if it.checkState(0) == Qt.Checked else Qt.Unchecked
                    self.blockSignals(True)
                    it.setData(0, self.LOADED, True)
                    if not kids:
                        it.setChildIndicatorPolicy(QTreeWidgetItem.DontShowIndicator)
                        it.setText(1, '空文件夹')
                    self.blockSignals(False)
                    if kids:
                        self.add_entries(it, kids, st, quiet=True)
                walk(it)
        walk(self.invisibleRootItem())
        if self.filter_text:
            self.apply_filter(self.filter_text)
        self.fit_height()
        self.selection_changed.emit()

    def apply_filter(self, q):
        """只显示名字里有 q（小写）的文件 / 文件夹和它们的上级文件夹（自动展开）；文件夹名字搜到时里面的全显示。
        返回搜到几个。"""
        self.filter_text = q
        found = 0
        self.blockSignals(True)     # 展开时不触发「点开文件夹去读」：有搜到东西的文件夹都已经读过了

        def walk(parent, show_all):
            nonlocal found
            any_shown = False
            for i in range(parent.childCount()):
                it = parent.child(i)
                e = it.data(0, self.ENTRY) or {}
                hit = q in (e.get('name') or '').lower()
                found += hit
                shown = show_all or hit
                if e.get('isDir') and it.childCount():
                    inner = walk(it, shown)
                    if inner and not shown and not it.isExpanded():
                        it.setExpanded(True)
                        self._auto_open.append(it)
                    shown = shown or inner
                it.setHidden(not shown)
                any_shown = any_shown or shown
            return any_shown
        walk(self.invisibleRootItem(), False)
        self.blockSignals(False)
        self.fit_height()
        return found

    def clear_filter(self):
        if not self.filter_text:
            return
        self.filter_text = ''
        self.blockSignals(True)

        def walk(parent):
            for i in range(parent.childCount()):
                it = parent.child(i)
                it.setHidden(False)
                walk(it)
        walk(self.invisibleRootItem())
        for it in self._auto_open:
            if shiboken6.isValid(it):
                it.setExpanded(False)
        self._auto_open = []
        self.blockSignals(False)
        self.fit_height()

    def matches(self):
        """搜到的条目：名字里有搜索词的（文件夹搜到时就是文件夹本身，不再往里找）"""
        out, q = [], self.filter_text

        def walk(parent):
            for i in range(parent.childCount()):
                it = parent.child(i)
                if it.isHidden():
                    continue
                e = it.data(0, self.ENTRY) or {}
                if q in (e.get('name') or '').lower():
                    out.append(it)
                elif e.get('isDir'):
                    walk(it)
        walk(self.invisibleRootItem())
        return out

    def select_only_matches(self):
        """只勾搜到的，别的全部取消"""
        hits = self.matches()
        self.blockSignals(True)
        for i in range(self.topLevelItemCount()):
            self.topLevelItem(i).setCheckState(0, Qt.Unchecked)
        for it in hits:
            it.setCheckState(0, Qt.Checked)
        self._sync_rest(partial=Qt.Unchecked)
        self.blockSignals(False)
        self.selection_changed.emit()

    def fit_height(self):
        rows = 0

        def count(parent):
            nonlocal rows
            for i in range(parent.childCount()):
                it = parent.child(i)
                if it.isHidden():
                    continue
                rows += 1
                if it.isExpanded():
                    count(it)
        count(self.invisibleRootItem())
        self.setFixedHeight(min(max(rows, 1), 10) * 30 + 12)


# ---------------------------------------------------------------- 解析页：一个网盘分享

class PanCard(Card):
    """解析页里的一个网盘分享。状态：opening 打开中 / password 要提取码 / error 出错 / list 文件列表。"""

    def __init__(self, win, link):
        super().__init__(radius=16)
        self.win, self.engine, self.link = win, win.pan, link
        self.provider = link.get('provider', '')
        self.state, self.error = 'opening', ''
        self.result, self.session = None, ''
        self.pwd = link.get('pwd') or ''
        self.pwd_label, self.pwd_wrong = '提取码', False
        self.req = None
        self.adding = False
        self.add_note = ''
        self.save_dir = win.pan_save_dir(self.provider)
        self.tree = None
        # 夸克、百度非会员的大文件要先临时转存到自己网盘：下载前就说清楚还放不放得下（见 _ask_stage）
        self.stage_row = None
        self._stage_seq = 0
        self._stage_blocked = False
        self._stage_timer = QTimer(self)
        self._stage_timer.setSingleShot(True)
        self._stage_timer.setInterval(250)
        self._stage_timer.timeout.connect(self._ask_stage)
        self.search = self.find_label = self.only_btn = None
        self._tree_req, self._tree_asked, self._tree_note = None, set(), ''
        self.v = QVBoxLayout(self)
        self.v.setContentsMargins(14, 14, 16, 14)
        self.v.setSpacing(12)
        self.body = None
        self.lines = QVBoxLayout()      # 这个分享的下载进度（每点一次下载一行）
        self.lines.setSpacing(10)
        self.v.addLayout(self.lines)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(lambda pos: self._menu(self.mapToGlobal(pos)))

    @property
    def key(self):
        return self.provider, self.link.get('id', '')

    @property
    def name(self):
        return PROVIDERS.get(self.provider, self.link.get('providerName') or '网盘')

    def share_url(self):
        """分享链接（有提取码时带上 pwd=，重新解析时不用再输入）。"""
        url = self.link.get('url', '')
        if self.pwd and self.provider != 'mega' and 'pwd=' not in url:
            url += ('&' if '?' in url else '?') + 'pwd=' + self.pwd
        return url

    # ---- 打开分享
    def open(self, pwd=None):
        self._stage_seq += 1
        self._stage_blocked = False
        if pwd is not None:
            self.pwd = pwd
        self.state, self.error = 'opening', ''
        self.render()
        if self.session:
            self.engine.call('closeShare', {'sessionId': self.session})
            self.session = ''
        self.req = self.engine.call('openShare', {'link': self.link, 'pwd': self.pwd}, self._on_open)

    def _on_open(self, res, err):
        self.req = None
        if not shiboken6.isValid(self):
            if res and res.get('sessionId'):
                self.engine.call('closeShare', {'sessionId': res['sessionId']})
            return
        if err:
            self.state, self.error = 'error', err
        elif res.get('needPassword'):
            self.state = 'password'
            self.pwd_label = res.get('passwordLabel') or '提取码'
            self.pwd_wrong = bool(res.get('wrongPassword'))
        else:
            self.state, self.result, self.session = 'list', res, res.get('sessionId', '')
            self.win.pan_record_parse(self)
        self.render()
        self.win._update_res_label()

    def close_share(self):
        if self.req:
            self.engine.cancel(self.req)
            self.req = None
        if self.session:
            self.engine.call('closeShare', {'sessionId': self.session})
            self.session = ''

    # ---- 界面
    def render(self):
        body = _clear()
        v = QVBoxLayout(body)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(12)
        top = QHBoxLayout()
        top.setSpacing(16)
        tile = ProviderTile(self.provider)
        top.addWidget(tile, 0, Qt.AlignTop)
        col = QVBoxLayout()
        col.setSpacing(7)
        top.addLayout(col, 1)
        v.addLayout(top)

        if self.state == 'list':
            self._render_list(v, col)
        else:
            title = ElidedLabel(self.link.get('url', ''), 'cardTitleDim')
            title.set_full_text(self.link.get('url', ''))
            col.addWidget(title)
            line = QHBoxLayout()
            line.setSpacing(8)
            line.addWidget(PlatformTag(self.name))
            act = QHBoxLayout()
            act.setSpacing(6)
            act.addStretch(1)
            if self.state == 'opening':
                tile.set_busy(True)
                line.addWidget(_label('正在找种子信息，一般几秒，最多等 3 分钟…' if self.provider == 'torrent' else '正在打开分享…', 'meta'))
                line.addStretch(1)
                col.addLayout(line)
                col.addStretch(1)
                act.addWidget(_button('移除', self.remove, 'ghost'))
            elif self.state == 'password':
                if self.pwd_wrong:
                    ic = QLabel()
                    ic.setPixmap(icons.pixmap('alert', c('err'), 15))
                    line.addWidget(ic)
                    line.addWidget(_label(f'{self.pwd_label}不对，请重新输入', 'metaError'))
                else:
                    line.addWidget(_label(f'这个分享需要{self.pwd_label}', 'meta'))
                line.addStretch(1)
                col.addLayout(line)
                col.addStretch(1)
                edit = QLineEdit()
                edit.setPlaceholderText(self.pwd_label)
                edit.setMaxLength(64)
                edit.setFixedWidth(200)
                ok = _button('确定', None, 'primary')
                submit = lambda: edit.text().strip() and self.open(edit.text().strip())   # noqa: E731
                edit.returnPressed.connect(submit)
                ok.clicked.connect(submit)
                act.addWidget(_button('移除', self.remove, 'ghost'))
                act.addWidget(edit)
                act.addWidget(ok)
                QTimer.singleShot(0, lambda e=edit: shiboken6.isValid(e) and e.setFocus())
            else:
                ic = QLabel()
                ic.setPixmap(icons.pixmap('alert', c('err'), 15))
                ic.setContentsMargins(0, 3, 0, 0)
                err = _label(self.error, 'metaError', wrap=True)      # 一行放不下就换行，别截断
                err.setContentsMargins(0, 1, 0, 0)
                line.itemAt(0).setAlignment(Qt.AlignTop)
                line.addWidget(ic, 0, Qt.AlignTop)
                line.addWidget(err, 1, Qt.AlignTop)
                col.addLayout(line)
                col.addStretch(1)
                act.addWidget(_button('移除', self.remove, 'ghost'))
                if error_code(self.error) == 'proxy':           # 连不上 Mega、PikPak：要开代理
                    act.addWidget(_button('代理设置', lambda: self.win._open_settings('network'), icon='globe'))
                act.addWidget(_button('重试', lambda: self.open(), icon='refresh'))
            col.addLayout(act)
        self._set_body(body)

    def _render_list(self, v, col):
        res = self.result
        entries = res.get('entries') or []
        title = res.get('title') or (entries[0]['name'] if len(entries) == 1 else self.link.get('url', ''))
        t = ElidedLabel(title, 'cardTitle')
        t.set_full_text(title, f'{title}\n{self.link.get("url", "")}')
        col.addWidget(t)
        line = QHBoxLayout()
        line.setSpacing(6)
        line.addWidget(PlatformTag(self.name))
        files = [e for e in entries if not e.get('isDir')]
        dirs = len(entries) - len(files)
        size = sum(max(0, e.get('size') or 0) for e in files)
        bits = []
        if dirs:
            bits.append(f'{dirs} 个文件夹')
        if files:
            bits.append(f'{len(files)} 个文件' + (f'（{fmt_bytes(size)}）' if size else ''))
        line.addWidget(ElidedLabel(' · '.join(bits) or '分享是空的', 'meta'), 1)
        col.addLayout(line)
        note = res.get('downloadNote') or ''
        if note:
            nl = QHBoxLayout()
            nl.setSpacing(8)
            ic = QLabel()
            ic.setPixmap(icons.pixmap('alert', c('warn'), 15))
            nl.addWidget(ic, 0, Qt.AlignTop)
            msg = _label(note, 'meta', wrap=True)
            nl.addWidget(msg, 1)
            col.addLayout(nl)
            col.addStretch(1)
            act = QHBoxLayout()
            act.addStretch(1)
            if self.provider in LOGIN_PROVIDERS:
                act.addWidget(_button(f'扫码登录{self.name}', lambda: self.win.pan_login(self.provider, self.recheck),
                                      'primary', icon='user'))
            col.addLayout(act)
        else:
            col.addStretch(1)
        # 文件树（只有一个文件时不显示：标题里已经有文件名和大小）
        single = len(entries) == 1 and not entries[0].get('isDir')
        head_w = _clear()
        head = QHBoxLayout(head_w)
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(8)
        self.all_box = QCheckBox('全选')
        head.addWidget(self.all_box)
        # 文件多 / 有文件夹时可以按文件名搜（没点开过的文件夹第一次搜的时候一起读出来）
        self.search = self.find_label = self.only_btn = None
        self._tree_req, self._tree_asked, self._tree_note = None, set(), ''
        if not single and (dirs or len(entries) > 15):
            self.search = QLineEdit()
            self.search.setObjectName('panSearch')
            self.search.setPlaceholderText('搜索文件名')
            self.search.setClearButtonEnabled(True)
            self.search.addAction(icons.icon('search', c('text3'), 16), QLineEdit.LeadingPosition)
            self.search.setMaximumWidth(220)
            timer = QTimer(self.search)
            timer.setSingleShot(True)
            timer.setInterval(250)
            timer.timeout.connect(self._on_search)
            self.search.textChanged.connect(lambda _t: timer.start())
            head.addWidget(self.search, 1)
            self.find_label = _label('', 'meta')
            head.addWidget(self.find_label)
            self.only_btn = _button('只选这些', self._select_matches, tip='只勾选搜到的，其它的全部取消')
            self.only_btn.hide()
            head.addWidget(self.only_btn)
        head.addStretch(1)
        self.sum_label = _label('', 'meta')
        head.addWidget(self.sum_label)
        v.addWidget(head_w)
        self.tree = PanTree(self)
        self.tree.add_entries(None, entries)
        self.tree.fit_height()
        self.tree.itemExpanded.connect(lambda *_: QTimer.singleShot(0, self._fit_tree))
        self.tree.itemCollapsed.connect(lambda *_: QTimer.singleShot(0, self._fit_tree))
        self.tree.selection_changed.connect(self._update_summary)
        self.all_box.clicked.connect(lambda on: self.tree.set_all(on))
        v.addWidget(self.tree)
        if single:
            head_w.hide()
            self.tree.hide()
        self.stage_row = _clear()
        sl = QHBoxLayout(self.stage_row)
        sl.setContentsMargins(0, 0, 0, 0)
        sl.setSpacing(8)
        self.stage_icon = QLabel()
        sl.addWidget(self.stage_icon, 0, Qt.AlignTop)
        self.stage_label = _label('', 'meta', wrap=True)
        sl.addWidget(self.stage_label, 1)
        self.stage_btn = _button(f'登录 {self.name}', lambda: self.win.pan_login(self.provider), icon='user')
        self.stage_btn.hide()
        sl.addWidget(self.stage_btn, 0, Qt.AlignTop)
        self.stage_row.hide()
        v.addWidget(self.stage_row)
        # 保存位置 + 下载
        foot = QHBoxLayout()
        foot.setSpacing(6)
        self.folder_btn = SelectButton('', 'folder')
        self.folder_btn.clicked.connect(self._folder_menu)
        foot.addWidget(self.folder_btn)
        foot.addStretch(1)
        self.add_label = _label('', 'metaBusy')
        foot.addWidget(self.add_label)
        more = IconButton('more', '更多', size=34, icon_size=18)
        more.clicked.connect(lambda: self._menu(more.mapToGlobal(QPoint(0, more.height() + 4))))
        foot.addWidget(more)
        self.dl_btn = _button('下载', self.download, 'primary', icon='download')
        foot.addWidget(self.dl_btn)
        v.addLayout(foot)
        self._update_folder_btn()
        self._update_summary()
        if note:
            self.dl_btn.setEnabled(False)
            self.dl_btn.setToolTip(note)

    def _fit_tree(self):
        if self.tree is not None and shiboken6.isValid(self.tree):
            self.tree.fit_height()

    def _on_search(self):
        tree = self.tree
        if self.search is None or tree is None or not shiboken6.isValid(tree):
            return
        q = self.search.text().strip().lower()
        if not q:
            tree.clear_filter()
            self.find_label.setText('')
            self.only_btn.hide()
            self.all_box.setText('全选')
            self._update_summary()
            return
        self.all_box.setText('全选搜到的')
        # 还没读过的文件夹一次读完（每一层），读完再搜一遍
        need = [i for i in tree.unloaded_dirs() if i not in self._tree_asked]
        if need and self._tree_req is None:
            self._tree_asked.update(need)
            self._tree_note = ''

            def done(res, err, t=tree):
                if not shiboken6.isValid(self):
                    return
                self._tree_req = None
                if self.tree is not t or not shiboken6.isValid(t):
                    return
                if err:
                    self._tree_note = f'有的文件夹没读出来：{err}'
                else:
                    res = res or {}
                    t.fill(res.get('dirs') or {})
                    self._tree_note = ('文件太多，只搜了前 2 万个' if res.get('truncated') else
                                       f'{res["failed"]} 个文件夹没读出来' if res.get('failed') else '')
                self._on_search()
            self._tree_req = self.engine.call('listTree', {'sessionId': self.session, 'ids': need}, done)
        n = tree.apply_filter(q)
        if self._tree_req is not None:
            text = f'找到 {n} 个，还在读取文件夹…'
        else:
            text = (f'找到 {n} 个' if n else '没有找到') + (f'（{self._tree_note}）' if self._tree_note else '')
        self.find_label.setText(text)
        self.only_btn.setVisible(n > 0)
        self._update_summary()

    def _select_matches(self):
        if self.tree is not None and shiboken6.isValid(self.tree):
            self.tree.select_only_matches()

    def _set_body(self, w):
        if self.body is not None:
            self.v.removeWidget(self.body)
            for sp in self.body.findChildren(Spark):
                sp.set_busy(False)
            self.body.hide()
            self.body.setParent(None)
            self.body.deleteLater()
        self.body = w
        self.v.insertWidget(0, w)

    def _update_summary(self):
        if self.tree is None:
            return
        picked = self.tree.picked()
        files = [e for e in picked if not e.get('isDir')]
        dirs = len(picked) - len(files)
        size = sum(max(0, e.get('size') or 0) for e in files)
        parts = []
        if files:
            parts.append(f'{len(files)} 个文件' + (f'（{fmt_bytes(size)}）' if size else ''))
        if dirs:
            parts.append(f'{dirs} 个文件夹')
        self.sum_label.setText(('已选 ' + '、'.join(parts)) if parts else '还没有选择')
        self.all_box.setChecked(self.tree.all_checked())
        note = (self.result or {}).get('downloadNote')
        self.dl_btn.setEnabled(bool(picked) and not self.adding and not note and not self._stage_blocked)
        if self.provider in STAGE_PROVIDERS and not note:
            self._stage_timer.start()       # 连着勾好几个时只问最后一次

    def _ask_stage(self):
        """问引擎：勾选的这些要不要先转存到自己网盘、空间够不够（文字由引擎写，电脑和手机用同一份）。"""
        if self.tree is None or not shiboken6.isValid(self.tree) or self.state != 'list':
            return
        self._stage_seq += 1
        sizes, folders = self.tree.picked_sizes()

        def done(res, err, seq=self._stage_seq):
            if err:
                log.info('查不了转存空间：%s', err)
                return
            if shiboken6.isValid(self) and seq == self._stage_seq and self.state == 'list':
                self._show_stage(res or {})
        self.engine.call('stageNote', {'sessionId': self.session, 'sizes': sizes, 'folders': folders}, done)

    def _show_stage(self, note):
        row = self.stage_row
        if row is None or not shiboken6.isValid(row):
            return
        warn = bool(note.get('warn'))
        self.stage_icon.setPixmap(icons.pixmap('alert' if warn else 'info', c('warn' if warn else 'text3'), 15))
        self.stage_label.setText(note.get('text') or '')
        login = bool(note.get('login'))
        self.stage_btn.setVisible(login)
        row.setVisible(bool(note.get('text')))
        # PikPak 只有部分文件需要登录，仍可勾选其余文件。
        blocked = login and self.provider in ('baidu', 'quark')
        if self._stage_blocked != blocked:
            self._stage_blocked = blocked
            self.dl_btn.setEnabled(not blocked and bool(self.tree.picked()) and not self.adding
                                   and not (self.result or {}).get('downloadNote'))
        if login and self.win.settings_panel is not None:
            panel = self.win.settings_panel
            account = panel.pan_accounts.get(self.provider) or {}
            if account.get('loggedIn') and not account.get('expired'):
                panel.refresh_pan_accounts()

    def _update_folder_btn(self):
        d = self.save_dir
        self.folder_btn.setText(os.path.basename(d.rstrip('\\/')) or d)
        self.folder_btn.setToolTip(ui.plain_tip(f'保存到：{d}\n（会按分享里的文件夹结构保存）'))

    def _folder_menu(self):
        ui.folder_menu(self.win, self.folder_btn, self.save_dir, lambda: reveal(self.save_dir),
                       self._choose_dir, self._set_dir)

    def _choose_dir(self):
        d = QFileDialog.getExistingDirectory(self.win, '选择保存位置', self.save_dir)
        if d:
            self._set_dir(os.path.normpath(d))

    def _set_dir(self, d):
        if ui.use_folder(self.win, d):
            self.save_dir = d
            self._update_folder_btn()

    def _menu(self, pos):
        m = ui.popup_menu(self.win)
        ic = lambda name: icons.icon(name, c('text2'))   # noqa: E731
        url = self.link.get('url', '')
        m.addAction(ic('copy'), '复制分享链接', lambda: QGuiApplication.clipboard().setText(self.share_url()))
        m.addAction(ic('external'), '在浏览器里打开', lambda: os.startfile(url) if url else None)
        if self.state == 'list':
            m.addAction(ic('refresh'), '重新读取', lambda: self.open())
        m.addSeparator()
        m.addAction(ic('trash'), '移除', self.remove)
        m.exec(pos)

    # ---- 登录后重新检查
    def recheck(self):
        if not self.session:
            self.open()
            return
        if self.provider in STAGE_PROVIDERS and self.result is not None and not self.result.get('downloadNote'):
            self._ask_stage()       # 本来就能下，只有转存的提醒会变：不重画，免得丢掉勾选
            return

        def done(note, err):
            if not shiboken6.isValid(self) or self.result is None:
                return
            if err:
                self.open()
                return
            self.result['downloadNote'] = note or ''
            self.render()
        self.engine.call('downloadNote', {'sessionId': self.session}, done)

    # ---- 下载
    def download(self, *, repeat=''):
        if self.tree is None or self.adding or self._stage_blocked:
            return
        picked = self.tree.picked()
        if not picked:
            self.win.notify('还没有勾选要下载的文件', 'error')
            return
        if self.tree.failed_preview_picked():
            self.win.notify('选中的文件夹未读完，请重新展开重试，或取消勾选该文件夹', 'error')
            return
        if self.tree.loading_partly_picked():
            self.win.notify('文件夹还在读取，读完再点下载（只勾了里面一部分时，要读完才知道勾了哪些）', 'error')
            return
        self.adding = True
        self.dl_btn.setEnabled(False)
        self.add_label.setText('正在添加…')
        res = self.result or {}
        if self.provider == 'torrent':      # 一个种子一个任务：标题就是种子名（下下来就是这个名字的文件夹）
            title = res.get('title') or picked[0]['name']
        elif len(picked) == 1:
            title = picked[0]['name']
        else:
            first = res.get('title') or picked[0]['name']
            title = f'{first} 等 {len(picked)} 项'
        save_dir = self.save_dir
        owner = self.win.cloud_account() if self.win.cloud_wanted() else ''

        def done(r, err):
            if shiboken6.isValid(self):
                self.adding = False
                self.add_label.setText('')
                self._update_summary()
            if err:
                if error_code(err) == 'session_expired' and shiboken6.isValid(self):
                    self.win.notify('解析结果过期了，已重新打开分享，请再点一次下载', 'error')
                    self.open()
                else:
                    self.win.notify(f'未能确认添加：{err}', 'error')
                return
            if r.get('duplicate'):
                _repeat_download(self, r['duplicate'])
                return
            added = r.get('added') or []
            errors = r.get('errors') or []
            if added:
                if not self.win.pan_new_batch(self if shiboken6.isValid(self) else None, self.provider, self.link,
                                              self.pwd, title, save_dir, added, owner=owner):
                    return
                if self.provider == 'torrent':      # 一个种子一个任务（里面是勾选的那些文件）
                    self.win.notify(f'已开始下载：{title}', 'ok')
                else:
                    self.win.notify(f'已开始下载 {len(added)} 个文件' + (f'，{len(errors)} 个没加进去' if errors else ''),
                                    'ok' if not errors else 'error')
            else:
                self.win.notify('没有加入任何文件' + (f'：{errors[0]}' if errors else ''), 'error')
            for e in errors[:20]:
                log.warning('网盘文件加入失败：%s', e)

        params = {'sessionId': self.session, 'entries': picked, 'saveDir': save_dir, 'repeatBatch': repeat}
        self.req = self.engine.call('addShareTasks', params, done)

    def on_add_progress(self, data):
        if self._tree_req is not None and data.get('sessionId') == self.session and self.find_label is not None \
                and shiboken6.isValid(self.find_label):      # 搜索时读取全部文件夹
            self.find_label.setText(f'正在读取文件夹：已读 {data.get("folders", 0)} 个…')
        if self.adding and data.get('sessionId') == self.session and shiboken6.isValid(self.add_label):
            self.add_label.setText(f'正在读取文件夹：已读 {data.get("folders", 0)} 个，找到 {data.get("files", 0)} 个文件')

    def remove(self):
        self.win.pan_remove_card(self)


# ---------------------------------------------------------------- 一批网盘下载的进度

def failed_reason(tasks, most=3):
    """失败的原因。大家都一样的只说一遍；不一样的写上是哪个文件，最多列 most 个。"""
    by = {}
    for t in tasks:
        if t.get('status') == FAILED:
            by.setdefault(t.get('error') or '下载失败', []).append(t.get('name') or '')
    if len(by) < 2:
        return next(iter(by), '')
    lines = [f'「{names[0]}」' + (f'等 {len(names)} 个' if len(names) > 1 else '') + f'：{err}' for err, names in by.items()]
    return '\n'.join(lines[:most] + (['……'] if len(lines) > most else []))


class PanBatchView(Card):
    """一批网盘下载。compact=True：解析页卡片里的一行进度；否则是「下载」页里的一张卡片（可以展开看每个文件）。"""

    PAGE_SIZE = 50

    def __init__(self, win, batch, compact):
        super().__init__(radius=14, fill=None if compact else 'surface', border=None if compact else 'border')
        self.win, self.batch, self.compact = win, batch, compact
        self.expanded = False
        self.page = 0
        self.file_rows = []
        self.b1 = IconButton('pause', '暂停', size=30, icon_size=17)
        self.b2 = IconButton('x', '删除任务', size=30, icon_size=17)
        self.b3 = IconButton('folder', '打开所在文件夹', size=30, icon_size=17)
        self.b1.clicked.connect(self._primary)
        self.b2.clicked.connect(self._secondary)
        self.b3.clicked.connect(lambda: reveal(self.batch.location(win.pan)))
        self.bar = ProgressLine(height=5 if compact else 6)
        self.status = _label('', 'metaStrong')
        self.detail = ElidedLabel('', 'meta')
        self.reason = _label('', 'meta', wrap=True)     # 失败的原因、下不动的原因：完整显示（比如要腾出多少空间，写在最后面）
        self.reason.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.reason.hide()
        # 没登录、登录失效造成的失败：旁边直接放登录按钮，登录好了自动接着下
        self.login_btn = _button(f'登录 {batch.provider_name}', lambda: self.win.pan_login(self.batch.provider), icon='user')
        self.login_btn.hide()
        why = QHBoxLayout()
        why.setSpacing(8)
        why.addWidget(self.reason, 1)
        why.addWidget(self.login_btn, 0, Qt.AlignTop)
        btns = QHBoxLayout()
        btns.setSpacing(2)
        for b in (self.b1, self.b2, self.b3):
            btns.addWidget(b)
        self.files_box = None
        if compact:
            v = QVBoxLayout(self)
            v.setContentsMargins(0, 0, 0, 0)
            v.setSpacing(6)
            v.addWidget(HLine())
            top = QHBoxLayout()
            top.setSpacing(8)
            icon = QLabel()
            icon.setPixmap(icons.pixmap('download', c('text3'), 15))
            top.addWidget(icon)
            self.tag = _label('', 'metaStrong')
            top.addWidget(self.tag)
            top.addWidget(self.status)
            top.addWidget(self.detail, 1)
            top.addLayout(btns)
            v.addLayout(top)
            v.addWidget(self.bar)
            v.addLayout(why)
        else:
            outer = QVBoxLayout(self)
            outer.setContentsMargins(12, 12, 12, 12)
            outer.setSpacing(10)
            h = QHBoxLayout()
            h.setSpacing(14)
            h.addWidget(ProviderTile(batch.provider, 112, 63, 8), 0, Qt.AlignTop)
            col = QVBoxLayout()
            col.setSpacing(6)
            self.name = ElidedLabel(batch.title, 'cardTitle')
            col.addWidget(self.name)
            line = QHBoxLayout()
            line.setSpacing(8)
            line.addWidget(PlatformTag(batch.provider_name))
            self.tag = ElidedLabel('', 'meta')
            line.addWidget(self.tag, 1)
            self.more_btn = IconButton('chevron_down', '查看每个文件', size=26, icon_size=15)
            self.more_btn.clicked.connect(self._toggle_files)
            line.addWidget(self.more_btn)
            col.addLayout(line)
            col.addWidget(self.bar)
            bottom = QHBoxLayout()
            bottom.setSpacing(8)
            bottom.addWidget(self.status)
            bottom.addWidget(self.detail, 1)
            col.addLayout(bottom)
            col.addLayout(why)
            h.addLayout(col, 1)
            h.addLayout(btns)
            outer.addLayout(h)
            self.pager = QWidget()
            pages = QHBoxLayout(self.pager)
            pages.setContentsMargins(0, 0, 0, 0)
            pages.setSpacing(6)
            self.first_page = _button('首页', lambda: self._page(0))
            self.prev_page = _button('上一页', lambda: self._page(self.page - 1))
            self.page_label = _label('', 'meta')
            self.next_page = _button('下一页', lambda: self._page(self.page + 1))
            self.last_page = _button('末页', lambda: self._page(len(batch.task_ids)))
            pages.addStretch()
            for button in (self.first_page, self.prev_page, self.page_label, self.next_page, self.last_page):
                pages.addWidget(button)
            pages.addStretch()
            self.pager.hide()
            outer.addWidget(self.pager)
            self.files_box = QVBoxLayout()
            self.files_box.setContentsMargins(126, 0, 0, 0)
            self.files_box.setSpacing(0)
            outer.addLayout(self.files_box)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(lambda pos: win.pan_batch_menu(self.batch, self.mapToGlobal(pos)))
        self.refresh()

    def mouseDoubleClickEvent(self, e):
        st = self.batch.stats(self.win.pan)
        if st['total'] and st['done'] == st['total']:
            path = self.batch.location(self.win.pan)
            if path and os.path.exists(path):
                os.startfile(path)

    def _primary(self):
        st = self.batch.stats(self.win.pan)
        if self._waiting_for_list(st['total']):
            if self._list_failed():
                self.win._pan_retry_engine()
            return
        if st['active']:
            self.win.pan_pause_batch(self.batch)
        elif st['paused'] or st['failed']:
            self.win.pan_resume_batch(self.batch)
        elif st['total'] and st['done'] == st['total']:
            path = self.batch.location(self.win.pan)
            if path and os.path.exists(path):
                os.startfile(path)
            else:
                self.win.notify('文件已被移动或删除', 'error')

    def _secondary(self):
        st = self.batch.stats(self.win.pan)
        if st['total'] and not st['active'] and st['done'] == st['total']:
            self.win.pan_clear_batch(self.batch)
        else:
            self.win.pan_delete_batch(self.batch)

    def _toggle_files(self):
        self.expanded = not self.expanded
        self.more_btn.set_icon('chevron_up' if self.expanded else 'chevron_down',
                               '收起' if self.expanded else '查看每个文件')
        self._render_files()

    def _page(self, page):
        self.page = page
        self._render_files()

    def _waiting_for_list(self, total):
        eng = self.win.pan
        return not eng.alive or (not getattr(eng, 'tasks_loaded', True) and total < len(self.batch.task_ids))

    def _list_failed(self):
        eng = self.win.pan
        return eng.alive and getattr(eng, '_list_failed', False)

    def _render_files(self):
        if self.compact:
            return
        # 按入队顺序固定位置，不能每次状态变化都把失败项搬到前面。
        tasks = self.batch.tasks(self.win.pan)
        if self._waiting_for_list(len(tasks)):
            # 引擎重连会先清空旧任务，再零星发几条更新。等全表到齐再核对页码和绑定操作。
            self.pager.hide()
            for row in self.file_rows:
                row.hide()
            return
        last = max(0, (len(tasks) - 1) // self.PAGE_SIZE)
        self.page = min(last, max(0, self.page))
        show = self.expanded and len(tasks) > 1
        self.pager.setVisible(show and last > 0)
        if show and last:
            self.page_label.setText(f'{self.page + 1} / {last + 1}')
            for b in (self.first_page, self.prev_page):
                b.setEnabled(self.page > 0)
            for b in (self.next_page, self.last_page):
                b.setEnabled(self.page < last)
        start = self.page * self.PAGE_SIZE
        visible = tasks[start:start + self.PAGE_SIZE] if show else []
        while len(self.file_rows) < len(visible):
            row = _FileRow(self.win)
            self.files_box.addWidget(row)
            self.file_rows.append(row)
        for i, row in enumerate(self.file_rows):
            if i < len(visible):
                row.bind(visible[i])
                row.show()
            else:
                row.hide()

    def refresh(self):
        eng = self.win.pan
        b = self.batch
        st = b.stats(eng)
        total = st['total']
        waiting = self._waiting_for_list(total)
        # 移除按整批 ID 提交，不允许对着重连时的几条更新误操作。
        self.b2.setEnabled(not waiting)
        self.setContextMenuPolicy(Qt.NoContextMenu if waiting else Qt.CustomContextMenu)
        if waiting:
            total = 0      # 部分列表不能代表整批的状态、数量和操作
        many = total > 1        # 好几个任务时才说「已完成 3/10 个文件」；BT 种子是一个任务（里面有多个文件）
        if self.compact:
            self.tag.setText(f'{st["files"]} 个文件' if total else '网盘下载')
        else:
            self.more_btn.setVisible(many)
            bits = [f'{st["files"]} 个文件' if total else '']
            if total and st['size'] and not st['unknown_size']:
                bits.append(fmt_bytes(st['size']))
            cloud_text, _ = self.win.cloud_status(f'batch:{b.id}')
            if not cloud_text and getattr(self.win, '_cloud_flags', None) and self.win._cloud_flags.get(str(b.id)) == self.win.cloud_account():
                cloud_text = '下完后上传云盘'
            bits.append(cloud_text)
            self.tag.set_full_text(' · '.join(x for x in bits if x), b.save_dir)
        if b.removing or not total:
            role, text = 'text3', '等待中' if waiting else '任务已删除'
            retry_list = waiting and self._list_failed() and not b.removing
            if b.removing:
                text = '正在移除'
            elif retry_list:
                role, text = 'err', '任务列表读取失败'
                self.b1.set_icon('refresh', '重新读取任务列表')
                self.b1.color_role = None
            elif b.remove_failed:
                role, text = 'err', '未确认移除，请重试'
            self.bar.set_state(0, 'text4')
            self.status.setText(text)
            self.detail.set_full_text('')
            self.reason.hide()
            self.login_btn.hide()
            self.b1.setEnabled(retry_list)
            self._render_files()
            self._style_status(role)
            return
        self.b1.setEnabled(True)
        reason = ''
        if st['active']:
            running = [t for t in b.tasks(eng) if t.get('status') == RUNNING]
            phase = next((t.get('phase') for t in running if t.get('phase')), '')
            if len(phase) > 18:         # 长的（种子下不动的原因）单独一行，能换行
                phase, reason = '', phase
            status = f'{st["progress"] * 100:.0f}%' + (f' · {phase}' if phase else '')
            role = 'brand'
            parts = [f'已完成 {st["done"]}/{total} 个文件' if many else '']
            if st['size']:
                parts.append(f'{fmt_bytes(st["downloaded"])} / {fmt_bytes(st["size"])}')
            if st['speed']:
                parts.append(f'{fmt_bytes(st["speed"])}/s')
            if st['eta']:
                parts.append(f'剩余 {human_eta(st["eta"])}')
            self.bar.set_state(st['progress'], 'brand')
            self.b1.set_icon('pause', '暂停')
            self.b1.color_role = None
            self.b2.set_icon('x', '删除任务')
        elif st['failed']:
            status, role = f'{st["failed"]} 个文件失败' if many else '下载失败', 'err'
            parts = [f'已完成 {st["done"]}/{total} 个文件' if many else '']
            self.bar.set_state(st['progress'], 'err')
            self.b1.set_icon('refresh', '重试失败的文件')
            self.b1.color_role = None
            self.b2.set_icon('x', '删除任务')
        elif st['paused']:
            status, role = '已暂停', 'text3'
            parts = [f'已完成 {st["done"]}/{total} 个文件' if many else '',
                     f'{fmt_bytes(st["downloaded"])} / {fmt_bytes(st["size"])}' if st['size'] else '']
            self.bar.set_state(st['progress'], 'text4')
            self.b1.set_icon('play', '继续')
            self.b1.color_role = None
            self.b2.set_icon('x', '删除任务')
        else:
            status, role = '已完成', 'ok'
            loc = b.location(eng)
            parts = ['校验通过' if st['verified'] == total else '', f'已存到 {loc}' if loc else '']
            self.bar.set_state(1, 'ok')
            self.b1.set_icon('play_circle', '打开')
            self.b1.color_role = 'ok'
            self.b2.set_icon('trash', '从列表移除（不删文件）')
        self.status.setText(status)
        self._style_status(role)
        self.detail.set_full_text('  ·  '.join(p for p in parts if p), b.location(eng))
        if st['failed'] and not st['active']:
            reason = failed_reason(b.tasks(eng))
        notice = next((t['notice'] for t in b.tasks(eng) if t.get('notice')), '')
        reason = '\n'.join(filter(None, (reason, notice)))
        if reason != self.reason.text():
            self.reason.setText(reason)
        self.reason.setVisible(bool(reason))
        self.login_btn.setVisible(bool(st['failed'] and not st['active'] and b.provider in LOGIN_PROVIDERS and
                                       any(needs_login(t) for t in b.tasks(eng) if t.get('status') == FAILED)))
        if self.expanded:
            self._render_files()

    def _style_status(self, role):
        self.status.setStyleSheet(f'color: {c(role).name()};')


class _FileRow(QWidget):
    """批次展开后的一个文件：名字、状态，失败的可以单独重试。"""

    def __init__(self, win):
        super().__init__()
        self.win = win
        self.task_id = None
        self._shown = None
        self._pressed = None
        h = QHBoxLayout(self)
        h.setContentsMargins(0, 3, 0, 3)
        h.setSpacing(8)
        self.icon = QLabel()
        self.name = ElidedLabel('', 'meta')
        self.state = ElidedLabel('', 'meta')
        self.state.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
        self.state.setMaximumWidth(240)
        self.action = IconButton('refresh', '重试', size=24, icon_size=14)
        self.action.pressed.connect(self._press)
        self.action.clicked.connect(self._act)
        h.addWidget(self.icon)
        h.addWidget(self.name, 1)
        h.addWidget(self.state)
        h.addWidget(self.action)
        self.setMinimumHeight(30)

    def _press(self):
        self._pressed = self._shown[:4]

    def hideEvent(self, event):
        self._pressed = None
        super().hideEvent(event)

    def _act(self):
        pressed, self._pressed = self._pressed, None
        if not pressed or pressed != self._shown[:4]:
            return
        t = self.win.pan.tasks.get(self.task_id)
        if not t or (t.get('id'), t.get('status'), t.get('name'), t.get('filePath')) != pressed:
            return
        if t.get('status') == FAILED:
            self.win.pan.call('resume', {'id': t['id']})
        elif t.get('status') == COMPLETED and t.get('filePath'):
            reveal(t['filePath'])

    def bind(self, t):
        # 进度事件会原地改字典，要比对值的快照。
        shown = tuple(t.get(k) for k in ('id', 'status', 'name', 'filePath', 'saveDir', 'size', 'downloaded', 'phase', 'error', 'notice'))
        if shown == self._shown:
            return
        old, self._shown = self._shown, shown
        if old and old[:4] != shown[:4]:
            self._pressed = None
        self.task_id = t['id']
        name = t.get('name', '')
        if not old or old[2] != name:
            self.icon.setPixmap(icons.pixmap(file_icon(name), c('text3'), 15))
        self.name.set_full_text(name, t.get('filePath') or t.get('saveDir') or name)
        s = t.get('status')
        size = t.get('size') or 0
        if s == COMPLETED:
            text, role = '完成' + (f' · {fmt_bytes(size)}' if size > 0 else ''), 'ok'
        elif s == FAILED:
            text, role = '失败：' + (t.get('error') or ''), 'err'
        elif s == RUNNING:
            pct = (t.get('downloaded') or 0) / size * 100 if size > 0 else 0
            text, role = f'{pct:.0f}%' + (f' · {t["phase"]}' if t.get('phase') else ''), 'brand'
        elif s == PAUSED:
            text, role = '已暂停', 'text3'
        else:
            text, role = '等待中', 'text3'
        self.state.set_full_text(text, '\n'.join(filter(None, (t.get('error') or text, t.get('notice')))))
        if not old or old[:4] != shown[:4]:
            self.state.setStyleSheet(f'color: {c(role).name()};')
            if s == FAILED:
                self.action.set_icon('refresh', '重试')
            elif s == COMPLETED:
                self.action.set_icon('folder', '打开所在文件夹')
            self.action.setVisible(s == FAILED or (s == COMPLETED and bool(t.get('filePath'))))


# ---------------------------------------------------------------- 扫码登录 / 验证码

class QRLoginDialog(QDialog):
    """网盘登录：用手机扫二维码；PikPak 是在浏览器里授权（PikPak 肯给的时候也有二维码，扫了在手机上授权）。
    每 1.5 秒查一次结果。exec() 返回真表示登录成功（账号信息在 self.account）。"""

    STATES = {'waiting': '等待扫码…', 'scanned': '已扫码，请在手机上确认登录', 'expired': '二维码已过期',
              'rejected': '已在手机上取消', 'confirmed': '登录成功'}
    WEB_STATES = {'waiting': '等你在浏览器里授权…', 'expired': '等得太久，这次登录已经失效', 'rejected': '没有登录成功',
                  'confirmed': '登录成功'}

    def __init__(self, parent, engine, provider):
        super().__init__(parent)
        self.engine, self.provider = engine, provider
        self.name = PROVIDERS.get(provider, provider)
        self.web = provider in BROWSER_LOGIN
        self.qr_id = self.link = ''
        self.account = None
        self._req = None
        self.setWindowTitle(f'登录 {self.name}' if self.web else f'{self.name}扫码登录')
        v = QVBoxLayout(self)
        v.setContentsMargins(26, 22, 26, 18)
        v.setSpacing(10)
        v.addWidget(_label(f'登录 {self.name}' if self.web else f'登录{self.name}', 'sectionTitle'))
        self.hint = _label('', 'rowDesc', wrap=True)
        v.addWidget(self.hint)
        if self.web:
            row = QHBoxLayout()
            row.setSpacing(8)
            row.addStretch(1)
            self.open_btn = _button('在浏览器里登录', self._open, 'primary', icon='external')
            row.addWidget(self.open_btn)
            self.copy_btn = _button('复制网址', self._copy, tip='默认浏览器不是你想用的那个时：复制以后粘贴到这台电脑的另一个浏览器里打开')
            row.addWidget(self.copy_btn)
            row.addStretch(1)
            v.addSpacing(4)
            v.addLayout(row)
            self.or_scan = _label(f'也可以用手机扫码，在手机上授权（手机也要能打开 {self.name}）：', 'meta', wrap=True)
            self.or_scan.setAlignment(Qt.AlignCenter)
            self.or_scan.hide()
            v.addWidget(self.or_scan)
        self.img = QLabel()
        self.img.setFixedSize(232, 232)
        self.img.setAlignment(Qt.AlignCenter)
        self.img.setStyleSheet('background: #ffffff; border-radius: 12px;')      # 二维码一直白底，深色模式也扫得出
        self.img.setVisible(not self.web)
        v.addWidget(self.img, 0, Qt.AlignHCenter)
        self.status = _label('', 'meta', wrap=self.web)
        self.status.setAlignment(Qt.AlignCenter)
        v.addWidget(self.status)
        kept = '登录信息加密保存在本机（只有当前 Windows 用户能解开），只用于下载网盘分享。'
        if self.web:
            kept = (f'授权是在 {self.name} 自己的网页上点的，本软件看不到你的密码。网页上会写这不是 {self.name} 发布的应用、'
                    f'没有核实过：第三方软件都这样，不是出错。') + kept
        v.addWidget(_label(kept, 'hint', wrap=True))
        btns = QHBoxLayout()
        if not self.web:
            btns.addWidget(_button('粘贴凭证登录…', self._token, 'ghost'))
        btns.addStretch(1)
        self.refresh_btn = _button('重新开始' if self.web else '刷新二维码', self.start, icon='refresh')
        self.refresh_btn.hide()
        btns.addWidget(self.refresh_btn)
        btns.addWidget(_button('取消', self.reject))
        v.addLayout(btns)
        self.setMinimumWidth(440 if self.web else 400)
        self.timer = QTimer(self, interval=1500)
        self.timer.timeout.connect(self._poll)
        self.start()

    def start(self):
        self.timer.stop()
        self.refresh_btn.hide()
        self.img.clear()
        self.link = ''
        if self.web:
            self.open_btn.setEnabled(False)
            self.copy_btn.setEnabled(False)
        self.status.setText(f'正在连接 {self.name}…' if self.web else '正在获取二维码…')

        def done(res, err):
            if not shiboken6.isValid(self):
                return
            if err:
                self.status.setText(f'连不上：{err}' if self.web else f'获取二维码失败：{err}')
                self.refresh_btn.show()
                return
            self.qr_id = res.get('id', '')
            self.hint.setText(res.get('hint') or '请用手机 App 扫码')
            pm = pixmap_from_data_uri(res.get('image', ''))
            if not pm.isNull():
                self.img.setPixmap(pm.scaled(212, 212, Qt.KeepAspectRatio, Qt.FastTransformation))   # 二维码不要平滑，边缘清楚好扫
            if self.web:
                self.link = res.get('link') or ''
                self.open_btn.setEnabled(bool(self.link))
                self.copy_btn.setEnabled(bool(self.link))
                self.or_scan.setVisible(not pm.isNull())
                self.img.setVisible(not pm.isNull())
            self._say('waiting')
            self.timer.start()
        self.engine.call('startQR', {'provider': self.provider}, done)

    def _say(self, state, message=''):
        self.status.setText(message or (self.WEB_STATES if self.web else self.STATES).get(state, state))

    def _open(self):
        if self.link and not QDesktopServices.openUrl(QUrl(self.link)):
            self._copy()
            self.status.setText('打不开默认浏览器。网址已经复制，请粘贴到浏览器里打开')

    def _copy(self):
        if self.link:
            QGuiApplication.clipboard().setText(self.link)
            self.status.setText('网址已经复制，粘贴到这台电脑的浏览器里打开')

    def _poll(self):
        if self._req is not None or not self.qr_id:
            return

        def done(res, err):
            self._req = None
            if not shiboken6.isValid(self) or not self.isVisible():
                return
            if err:
                self.status.setText(f'查询{"登录" if self.web else "扫码"}结果失败：{err}')
                return
            state = res.get('state', '')
            if state != 'waiting' or not self.web:      # 浏览器登录：等着的时候留着「网址已经复制」这些话
                self._say(state, res.get('message') or '')
            if state == 'confirmed':
                self.timer.stop()
                self.account = res.get('account')
                if self.web:                            # 人还在浏览器那边：把软件叫到前面来
                    self.activateWindow()
                    QApplication.alert(self)
                self.accept()
            elif state in ('expired', 'rejected'):
                self.timer.stop()
                if self.web:
                    self.open_btn.setEnabled(False)
                    self.copy_btn.setEnabled(False)
                self.refresh_btn.show()
        self._req = self.engine.call('pollQR', {'provider': self.provider, 'qrId': self.qr_id}, done)

    def _token(self):
        text, placeholder = TOKEN_HELP.get(self.provider, ('粘贴网页版的登录凭证。', ''))
        dlg = TextDialog(self, f'粘贴{self.name}登录凭证', '', hint='备用方式：' + text, placeholder=placeholder)
        if not dlg.exec() or not dlg.value:
            return
        self.status.setText('正在验证…')

        def done(res, err):
            if not shiboken6.isValid(self):
                return
            if err:
                self.status.setText(f'登录失败：{err}')
                return
            self.account = res
            self.timer.stop()
            self.accept()
        self.engine.call('loginToken', {'provider': self.provider, 'token': dlg.value}, done)

    def done(self, r):
        self.timer.stop()
        if self._req is not None:
            self.engine.cancel(self._req)
            self._req = None
        super().done(r)



class CaptchaDialog(QDialog):
    """网盘要求输入图片验证码（百度偶尔会要）。"""

    def __init__(self, parent, cap):
        super().__init__(parent)
        self.cap = cap
        self.code = ''
        self.refresh = False        # 看不清，换一张
        name = PROVIDERS.get(cap.get('provider', ''), '网盘')
        self.setWindowTitle(f'{name}验证码')
        v = QVBoxLayout(self)
        v.setContentsMargins(24, 20, 24, 18)
        v.setSpacing(10)
        v.addWidget(_label(f'{name}需要输入验证码', 'sectionTitle'))
        if cap.get('prompt'):
            v.addWidget(_label(cap['prompt'], 'rowDesc', wrap=True))
        img = QLabel()
        pm = pixmap_from_data_uri(cap.get('image', ''))
        if not pm.isNull():         # 百度给的图很小（一百来个像素宽），放大了才看得清
            r = self.devicePixelRatioF()
            pm = pm.scaled(QSize(320, 96) * r, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            pm.setDevicePixelRatio(r)
            img.setPixmap(pm)
        img.setAlignment(Qt.AlignCenter)
        img.setStyleSheet('background: #ffffff; border-radius: 8px; padding: 8px;')
        v.addWidget(img)
        self.edit = QLineEdit()
        self.edit.setPlaceholderText('图片里的字符')
        self.edit.setMaxLength(32)
        self.edit.returnPressed.connect(self.accept)
        v.addWidget(self.edit)
        btns = QHBoxLayout()
        btns.addWidget(_button('看不清，换一张', self._change))
        btns.addStretch(1)
        btns.addWidget(_button('取消', self.reject))
        ok = _button('提交', self.accept, 'primary')
        ok.setDefault(True)
        btns.addWidget(ok)
        v.addLayout(btns)
        self.setMinimumWidth(400)
        self.edit.setFocus()

    def _change(self):
        self.refresh = True
        self.reject()

    def accept(self):
        self.code = self.edit.text().strip()
        if self.code:
            super().accept()


# ---------------------------------------------------------------- 主窗口里的网盘逻辑

class PanMixin:
    """MainWindow 里和网盘有关的部分。需要主窗口提供：settings、history、notify、res_list、task_list、tasks_empty……"""

    def _pan_init(self):
        self.pan = Engine(self)
        self.pan_cards = {}          # (平台, 分享ID) → PanCard
        self.pan_batches = {}        # 批次 ID → Batch
        self._pan_receipts = {}      # 引擎批次号 → 本地批次 ID，保留已移除的编号以拦住迟到回信
        self.pan_views = {}          # 批次 ID → 下载页卡片
        self.pan_lines = {}          # 批次 ID → 解析页卡片里的进度行
        self._pan_captchas = set()
        self._pan_captcha_open = False
        self.pan.tasks_changed.connect(self._pan_on_tasks)
        self.pan.progress.connect(lambda _: self._pan_refresh_views())
        self.pan.add_progress.connect(self._pan_on_add_progress)
        self.pan.captcha.connect(self._pan_on_captcha)
        self.pan.failed.connect(self._pan_failed)
        self.pan.ready.connect(self._pan_on_ready)
        if self.history:
            for row in self.history.batches(('active', 'done')):
                self.pan_batches[row['id']] = Batch(row)
        QTimer.singleShot(300, lambda: self.pan.start(self.settings.download_dir))

    def _pan_failed(self, msg):
        self._append_log('error', f'网盘：{msg}')
        self.notice.show_notice(msg if self.pan.alive else '网盘解析组件未运行', '重试', self._pan_retry_engine)
        self._pan_refresh_views()

    def _pan_retry_engine(self):
        self.pan.retry(self.settings.download_dir)
        self._pan_refresh_views()

    def _pan_on_ready(self, data):
        self._pan_receipts.clear()
        if self.notice._on_click == self._pan_retry_engine:
            self.notice.hide()
        warnings = [data.get('loginWarning')]
        cleanup = data.get('cleanup') or {}
        if cleanup.get('pending') or cleanup.get('retained'):
            warnings.append(f'网盘临时转存待清理 {cleanup.get("pending", 0)} 项，累计保留 {cleanup.get("retained", 0)} 项。请在网盘核对。')
        if any(warnings):
            self.notice.show_notice('  '.join(filter(None, warnings)))
        self._pan_apply_proxy()
        for b in sorted(self.pan_batches.values(), key=lambda x: x.ts):
            if b.state == 'done' and not getattr(self, '_pan_started', False) and str(b.id) not in self._cloud_flags:
                # 上次就已经全部下完的批次：和视频一样，重新打开软件后不再列在「下载」页（下载历史里还有）
                self.pan_clear_batch(b)
                continue
            self._pan_add_view(b)
        self._pan_started = True
        if self.settings_panel is not None:
            self.settings_panel.refresh_pan_accounts()      # 设置开得早，还写着「正在启动」

    def _pan_apply_proxy(self):
        """网盘和视频用同一个代理设置（网盘部分重启软件后生效）。"""
        st = dict(self.pan.settings)
        proxy = (self.settings.proxy or '').strip()
        if st and st.get('proxy', '') != proxy:
            st['proxy'] = proxy
            self.pan.call('saveSettings', {'settings': st}, lambda r, e: r and self.pan.settings.update(r))

    def pan_save_dir(self, provider):
        """网盘文件保存到下载目录（按平台分文件夹时放进「百度网盘」这样的子文件夹）。"""
        d = self.settings.download_dir
        if getattr(self.settings, 'subfolder', 'none') != 'none':
            d = os.path.join(d, PROVIDERS.get(provider, provider))
        return d

    def pan_record_parse(self, card):
        """分享打开成功：记一条解析记录（历史记录页 + 网盘分区）。"""
        res = card.result or {}
        entries = res.get('entries') or []
        files = [e for e in entries if not e.get('isDir')]
        dirs = len(entries) - len(files)
        size = sum(max(0, e.get('size') or 0) for e in files)
        bits = [f'{dirs} 个文件夹' if dirs else '', f'{len(files)} 个文件' if files else '', fmt_bytes(size) if size else '']
        title = res.get('title') or (entries[0]['name'] if entries else card.link.get('url', ''))
        self._record_parse(PAN, f'pan:{card.provider}:{card.link.get("id", "")}', title, card.name, '', card.share_url(),
                           ' · '.join(b for b in bits if b), len(entries), size)

    # ---- 解析页
    def _pan_submit_links(self, links):
        """把识别到的网盘分享放进解析页（已经在列表里的不重复加）。返回新加的个数。"""
        n = 0
        for link in links:
            key = (link.get('provider', ''), link.get('id', ''))
            if key in self.pan_cards and shiboken6.isValid(self.pan_cards[key]):
                old = self.pan_cards[key]
                if old.state in ('error', 'password') and link.get('pwd') and link.get('pwd') != old.pwd:
                    old.open(link['pwd'])
                elif old.state == 'error':
                    old.open()
                self._pan_last_hit = old
                continue
            card = PanCard(self, link)
            self.pan_cards[key] = card
            self.res_list.insertWidget(n, card)
            card.open()
            n += 1
        if n:
            self._update_res_label()
        return n

    def pan_remove_card(self, card):
        card.close_share()
        self.pan_cards.pop(card.key, None)
        for bid, line in list(self.pan_lines.items()):
            if shiboken6.isValid(line) and line.parent() is card:
                self.pan_lines.pop(bid, None)
        self.res_list.removeWidget(card)
        for sp in card.findChildren(Spark):
            sp.set_busy(False)
        card.hide()
        card.setParent(None)
        card.deleteLater()
        self._update_res_label()

    def _pan_clear_cards(self):
        for card in list(self.pan_cards.values()):
            if shiboken6.isValid(card):
                self.pan_remove_card(card)
        self.pan_cards.clear()

    def _pan_on_add_progress(self, data):
        for card in self.pan_cards.values():
            if shiboken6.isValid(card):
                card.on_add_progress(data)

    # ---- 批次
    def pan_new_batch(self, card, provider, link, pwd, title, save_dir, added, *, recovered=False, owner=''):
        receipt = added[0].get('batchId')
        ids = [t['id'] for t in added]
        url = card.share_url() if card is not None else link.get('url', '')
        share_id = link.get('id', '')
        if receipt and receipt in self._pan_receipts:
            b = self.pan_batches.get(self._pan_receipts[receipt])
            if (not b or b.removing or b.remove_failed or b.provider != provider or set(b.task_ids) != set(ids)
                    or recovered or not getattr(b, '_awaiting_reply', False)):
                return
            # 增量事件先到，随后仍在等待的原请求正常返回。补全同一张卡，不新建、不覆盖进度。
            if self.history:
                self.history.update_batch(b.id, title=title, share_id=share_id, url=url, save_dir=save_dir, task_ids=ids)
            b.title, b.share_id, b.url, b.save_dir, b.task_ids = title, share_id, url, save_dir, ids
            view = self.pan_views.get(b.id)
            if view is not None:
                view.name.set_full_text(title)
                view.refresh()
        else:
            for t in added:
                self.pan.tasks.setdefault(t['id'], t)
            if self.history:
                bid = self.history.add_batch(provider, share_id, title, url, save_dir, ids)
            else:
                bid = min([0, *self.pan_batches, *self._pan_receipts.values()]) - 1
            b = Batch({'id': bid, 'provider': provider, 'share_id': share_id, 'title': title, 'url': url,
                       'save_dir': save_dir, 'task_ids': ids, 'ts': now(), 'state': 'active', 'record_id': None})
            self.pan_batches[b.id] = b
            if receipt:
                self._pan_receipts[receipt] = b.id
            self._pan_add_view(b)
        b._awaiting_reply = recovered
        if not recovered and owner and self.cloud_wanted() and owner == self.cloud_account():
            self.cloud_flag_batch(b.id)
            if b.state == 'done' and all(self.pan.tasks.get(i, {}).get('status') == COMPLETED for i in ids):
                self.cloud_batch_finished(b)
        if card is not None:
            self._pan_add_line(b, card)
        self._refresh_status()
        return b

    def _pan_add_line(self, b, card):
        line = PanBatchView(self, b, compact=True)
        card.lines.addWidget(line)
        self.pan_lines[b.id] = line

    def _pan_recover_batches(self, updated):
        # 任务事件可能拆成多次，不能拿半批建卡。重开后的完整快照会带回各批实际剩余数量。
        missing = {t['batchId'] for t in updated if t.get('batchId') and t['batchId'] not in self._pan_receipts}
        if not missing:
            return
        known = {tid: b.id for b in self.pan_batches.values() for tid in b.task_ids}
        groups = {}
        for t in self.pan.tasks.values():
            receipt = t.get('batchId')
            if receipt in missing:
                if t['id'] in known:
                    self._pan_receipts[receipt] = known[t['id']]
                groups.setdefault(receipt, []).append(t)
        for receipt, tasks in groups.items():
            first = tasks[0]
            if receipt in self._pan_receipts or len(tasks) != first.get('batchSize'):
                continue
            title = first.get('name') or '已加入的下载'
            if len(tasks) > 1:
                title += f' 等 {len(tasks)} 个文件'
            # 没有原卡片时不猜分享链接、账号或自动上传设置。
            self.pan_new_batch(None, first['provider'], {}, '', title, first.get('saveDir', ''), tasks, recovered=True)

    def _pan_add_view(self, b):
        if b.id in self.pan_views:
            return
        view = PanBatchView(self, b, compact=False)
        self.task_list.insertWidget(0, view)
        self.pan_views[b.id] = view
        self.tasks_empty.hide()

    def _pan_drop_views(self, bid):
        for views in (self.pan_views, self.pan_lines):
            v = views.pop(bid, None)
            if v is not None and shiboken6.isValid(v):
                v.hide()
                v.setParent(None)
                v.deleteLater()
        self.tasks_empty.setVisible(not (self.task_views or self.pan_views))

    def _pan_refresh_views(self):
        for views in (self.pan_views, self.pan_lines):
            for bid, v in list(views.items()):
                if shiboken6.isValid(v):
                    v.refresh()
                else:
                    views.pop(bid, None)
        self._refresh_status()

    def _pan_on_tasks(self, updated, removed):
        if self.pan.tasks_loaded and self.notice._on_click == self._pan_retry_engine:
            self.notice.hide()
        if self.pan.tasks_loaded and self.pan.alive:
            self._pan_recover_batches(updated)
        self._pan_check_batches()
        self._pan_refresh_views()

    def _pan_check_batches(self):
        """每批的任务都结束（没有在下载或排队的）时，把下好的文件写进下载历史；全部完成时提醒。"""
        if not self.pan.alive or not self.pan.tasks_loaded:
            return
        for b in list(self.pan_batches.values()):
            if b.removing or (b.remove_failed and not b.tasks(self.pan)):
                continue
            if b.state == 'done' and str(b.id) in self._cloud_flags:
                tasks = b.tasks(self.pan)
                if tasks and len(tasks) == len(b.task_ids) and all(t.get('status') == COMPLETED for t in tasks):
                    self.cloud_batch_finished(b)
            if b.state != 'active':
                continue
            st = b.stats(self.pan)
            if st['total'] == 0:          # 任务都被删了
                b.state = 'done' if b.record_id else 'cleared'
                if self.history and b.id > 0:
                    self.history.update_batch(b.id, state=b.state)
                if b.state == 'cleared':
                    self._pan_drop_views(b.id)
                continue
            if st['active'] or st['paused']:
                continue
            if st['done'] == st['total']:
                b.state = 'done'
                if self.history and b.id > 0:
                    self.history.update_batch(b.id, state='done')
                what = {'telegram': 'Telegram', 'torrent': 'BT '}.get(b.provider, '网盘')
                self.notify(f'{what}下载完成：{b.title}', 'ok')
                if st['total'] == len(b.task_ids):
                    self.cloud_batch_finished(b)
                if self.settings.notify_done and not self.isActiveWindow():
                    self._tray_message(f'{what}下载完成', f'{b.title}（{st["files"]} 个文件）')
                if self.settings.notify_sound:
                    try:
                        import winsound
                        winsound.MessageBeep(winsound.MB_ICONASTERISK)
                    except Exception:  # noqa: BLE001
                        QApplication.beep()
            elif st['failed'] and getattr(b, '_warned', 0) != st['failed']:
                b._warned = st['failed']
                what = {'telegram': 'Telegram', 'torrent': 'BT '}.get(b.provider, '网盘')
                failed = f'{st["failed"]} 个文件下载失败' if st['total'] > 1 else '下载失败'
                self.notify(f'{b.title}：{failed}，可以在「下载」页重试', 'error')
                if self.settings.notify_done and not self.isActiveWindow():
                    self._tray_message(f'{what}下载失败', f'{b.title}\n{failed}', QSystemTrayIcon.Warning)

    def _pan_active_ids(self, b, statuses):
        return [t['id'] for t in b.tasks(self.pan) if t.get('status') in statuses]

    def pan_pause_batch(self, b):
        self.pan.call('pauseMany', {'ids': self._pan_active_ids(b, (RUNNING, QUEUED))})

    def pan_resume_batch(self, b):
        self.pan.call('resumeMany', {'ids': self._pan_active_ids(b, (PAUSED, FAILED))})

    def pan_retry_failed(self, b):
        self.pan.call('resumeMany', {'ids': self._pan_active_ids(b, (FAILED,))})

    def pan_clear_batch(self, b):
        """从下载列表里移除（文件保留）。"""
        self._pan_remove_batch(b, False)

    def _pan_remove_batch(self, b, delete_files):
        if b.removing or self.pan_batches.get(b.id) is not b:
            return
        b.removing, b.remove_failed = True, False
        self._pan_refresh_views()

        def finish(_result, error):
            if not b.removing or self.pan_batches.get(b.id) is not b:
                return
            b.removing = False
            if error:
                b.remove_failed = True
                self._pan_add_view(b)
                self._pan_refresh_views()
                self.notify(f'未能确认移除，请核对任务和文件后重试：{error}', 'error')
                return
            if self.history and b.id > 0:
                self.history.update_batch(b.id, state='cleared')
            if str(b.id) in self._cloud_flags:
                self.cloud_flag_batch(b.id, False)
            b.state = 'done' if b.record_id else 'cleared'
            self.pan_batches.pop(b.id, None)
            self._pan_drop_views(b.id)
            report = _result if isinstance(_result, dict) else {}
            kept = sum(1 for item in report.get('items') or [] if item.get('status') == 'kept' and item.get('reason') != 'requested')
            failed = report.get('failed', 0)
            if kept or failed:
                self.notify(f'任务已移除。已删除 {report.get("deleted", 0)} 个文件，无法核实归属而保留 {kept} 个，未能删除 {failed} 个。请检查保存目录。',
                            'error' if failed else 'info')

        self.pan.call('removeMany', {'ids': list(b.task_ids), 'deleteFile': bool(delete_files)}, finish)

    def pan_delete_batch(self, b, delete_files=None):
        st = b.stats(self.pan)
        if delete_files is None:
            q = f'删除「{b.title}」的 {st["total"]} 个下载任务？' if st['total'] > 1 else f'删除下载任务「{b.title}」？'
            choice = ui.ask(self, q, '没下完的会停止。',
                            (('取消', None, ''), ('连同已下载的文件一起删除', 'drop', 'danger'),
                             ('只删除任务，保留文件', 'keep', 'primary')), width=560)
            if choice not in ('keep', 'drop'):
                return
            delete_files = choice == 'drop'
        self._pan_remove_batch(b, delete_files)

    def pan_batch_menu(self, b, pos):
        m = ui.popup_menu(self)
        ic = lambda name: icons.icon(name, c('text2'))   # noqa: E731
        st = b.stats(self.pan)
        loc = b.location(self.pan)
        a = m.addAction(ic('folder'), '打开所在文件夹', lambda: reveal(loc))
        a.setEnabled(bool(loc))
        m.addSeparator()
        if st['active']:
            m.addAction(ic('pause'), '暂停', lambda: self.pan_pause_batch(b))
        if st['paused']:
            m.addAction(ic('play'), '继续', lambda: self.pan_resume_batch(b))
        if st['failed']:
            m.addAction(ic('refresh'), f'重试失败的 {st["failed"]} 个文件', lambda: self.pan_retry_failed(b))
        if b.url:
            m.addAction(ic('copy'), '复制分享链接', lambda: QGuiApplication.clipboard().setText(b.url))
            m.addAction(ic('refresh'), '重新解析这个分享', lambda: self._submit_text(b.url))
        if st['done']:
            self.cloud_batch_menu(m, b)
            if self.cloud and (self.cloud.group_state(f'batch:{b.id}') or ('',))[0] == 'failed':
                m.addAction(ic('refresh'), '重试上传到云盘', lambda: self.cloud_retry(f'batch:{b.id}'))
        m.addSeparator()
        if st['total'] and not st['active'] and st['done'] == st['total']:
            m.addAction(ic('x'), '从列表移除（不删文件）', lambda: self.pan_clear_batch(b))
        m.addAction(ic('trash'), '删除任务…', lambda: self.pan_delete_batch(b))
        m.exec(pos)

    def _pan_clear_finished(self):
        """「清除已结束」：全部下完的批次从列表移除（文件保留）。"""
        for b in list(self.pan_batches.values()):
            st = b.stats(self.pan)
            if st['total'] and not st['active'] and not st['paused'] and st['done'] == st['total']:
                self.pan_clear_batch(b)

    def _pan_counts(self):
        out = {'running': 0, 'queued': 0, 'done': 0, 'failed': 0, 'paused': 0}
        for t in self.pan.tasks.values():
            s = t.get('status')
            key = {RUNNING: 'running', QUEUED: 'queued', COMPLETED: 'done', FAILED: 'failed', PAUSED: 'paused'}.get(s)
            if key:
                out[key] += 1
        return out

    # ---- 登录
    def pan_recheck_cards(self, provider):
        """登录状态变了：已经打开的分享重新看一下能不能下。"""
        for card in self.pan_cards.values():
            if shiboken6.isValid(card) and card.provider == provider and card.state == 'list':
                card.recheck()

    def pan_login(self, provider, after=None):
        if not self.pan.alive:
            self.notify(self.pan.error or '网盘解析组件没有运行', 'error')
            return False
        dlg = QRLoginDialog(self, self.pan, provider)
        if dlg.exec():
            acc = dlg.account or {}
            who = acc.get('nickname') or ''
            vip = acc.get('vip') or ''
            space = ' ' if provider in BROWSER_LOGIN else ''        # PikPak 是英文名，前面空一格
            self.notify(f'已登录{space}{PROVIDERS.get(provider, provider)}' + (f'：{who}' if who else '') +
                        (f'（{vip}）' if vip else ''), 'ok')
            if self.settings_panel is not None and hasattr(self.settings_panel, 'refresh_pan_accounts'):
                self.settings_panel.refresh_pan_accounts()
            self.pan_recheck_cards(provider)
            # 之前因为没登录、登录失效而失败的：登录好了接着下，不用一个个点重试
            again = [t['id'] for t in self.pan.tasks.values()
                     if t.get('provider') == provider and t.get('status') == FAILED and needs_login(t)]
            if again:
                self.pan.call('resumeMany', {'ids': again})
            if after:
                after()
            return True
        return False

    # ---- 验证码
    def _pan_on_captcha(self):
        if self._pan_captcha_open:
            return

        def got(res, err):
            if err or not res:
                return
            for cap in res:
                if cap['id'] in self._pan_captchas:
                    continue
                self._pan_captchas.add(cap['id'])
                self._pan_captcha_open = True
                self._show_from_tray()
                dlg = CaptchaDialog(self, cap)
                ok = dlg.exec()
                self._pan_captcha_open = False
                if dlg.refresh:
                    self.pan.call('refreshCaptcha', {'id': cap['id']})          # 新图来了会再弹一次
                elif ok:
                    self.pan.call('submitCaptcha', {'id': cap['id'], 'code': dlg.code})
                else:
                    self.pan.call('cancelCaptcha', {'id': cap['id']})
                QTimer.singleShot(200, self._pan_on_captcha)      # 期间可能又来了新的
                return
        self.pan.call('pendingCaptchas', None, got)
