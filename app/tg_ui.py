"""Telegram 频道 / 群组 / 机器人的界面（电脑版）：解析页里的频道卡片、登录窗口、「我的 Telegram 对话」，以及主窗口里的 TgMixin。

和网盘共用后台的下载引擎（pan-engine，Telegram 部分在 pan/internal/provider/telegram）：
- 粘贴频道链接（t.me/用户名）、消息链接（t.me/用户名/123、私有频道的 t.me/c/…/123）或邀请链接（t.me/+…），
  解析页出现一张频道卡片：按「视频 / 音频 / 语音 / 视频消息 / 文件」分类，先扫描最新的 100 个，
  不够再点「继续扫描」或「全部扫描」；勾选后点「下载」。和机器人的私聊（t.me/xxx_bot）、自己的收藏夹也是一样的卡片。
- 要先用自己的 Telegram 账号登录（扫码，或手机号 + 验证码，开了两步验证的还要密码）：
  Telegram 没有网页 cookies 可以用，公开频道的网页预览也看不到大文件和「限制保存」的频道。
- 每点一次「下载」= 一个批次（和网盘一样在卡片下方和「下载」页显示进度）。打开频道成功记一条解析记录（网盘分区里的 Telegram）。
"""
import datetime
import logging
import os
import re

import shiboken6
from PySide6.QtCore import QEvent, QPoint, QRectF, QSize, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QGuiApplication, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QSizePolicy,
    QStackedWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from . import icons, theme, ui
from .history import PAN
from .pan import error_code, fmt_bytes
from .tg import (  # noqa: F401  （is_tg_url 等给 gui.py 用）
    KIND_ICONS, KIND_NAMES, KINDS, MY_TELEGRAM, NAME, PRIVATE_KINDS, PROVIDER, SAVED_URL, SCAN_BATCH, fmt_count, fmt_dur,
    has_tg_link, is_tg_url, item_meta, link_key, peer_label, safe_dir_name, system_proxy,
)
from .pan_ui import _button, _clear, _label, _repeat_download, pixmap_from_data_uri, reveal
from .theme import c
from .ui import Card, Chip, IconButton, PlatformTag, SelectButton, Spark
from .widgets import ElidedLabel

log = logging.getLogger(__name__)

THUMB_W, THUMB_H = 64, 36


def _rounded(pm, w, h, radius):
    """缩略图裁成圆角（铺满 w×h，多出来的裁掉）。"""
    out = QPixmap(w * 2, h * 2)
    out.setDevicePixelRatio(2)
    out.fill(Qt.transparent)
    if pm.isNull():
        return out
    src = pm.scaled(w * 2, h * 2, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
    p = QPainter(out)
    p.setRenderHint(QPainter.Antialiasing)
    path = QPainterPath()
    path.addRoundedRect(QRectF(0, 0, w, h), radius, radius)
    p.setClipPath(path)
    p.drawPixmap(QRectF(0, 0, w, h), src, QRectF((src.width() - w * 2) / 2, (src.height() - h * 2) / 2, w * 2, h * 2))
    p.end()
    return out


def _icon_tile(name, w, h):
    """没有缩略图时：浅灰圆角底 + 线条图标。"""
    out = QPixmap(w * 2, h * 2)
    out.setDevicePixelRatio(2)
    out.fill(Qt.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    p.setBrush(c('selected' if theme.is_dark() else 'subtle'))
    p.drawRoundedRect(QRectF(0, 0, w, h), 5, 5)
    s = min(w, h) * 0.55
    icons.paint(p, name, QRectF((w - s) / 2, (h - s) / 2, s, s), c('text3'))
    p.end()
    return out


# ---------------------------------------------------------------- 卡片左边的头像

class TgTile(QWidget):
    """卡片左边的「封面」：浅灰圆角底 + 频道头像（圆形；没有头像时是 Telegram 的 logo，收藏夹是书签）。打开时显示转动的星芒。"""

    icon = 'brand_telegram'

    def __init__(self, w=176, h=99, radius=10, parent=None):
        super().__init__(parent)
        self.radius = radius
        self.setFixedSize(w, h)
        self.avatar = QPixmap()
        self.spark = None

    def set_avatar(self, uri):
        self.avatar = pixmap_from_data_uri(uri) if uri else QPixmap()
        self.update()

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
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(QPen(c('border'), 1))
        p.setBrush(c('selected' if theme.is_dark() else 'subtle'))
        p.drawRoundedRect(r, self.radius, self.radius)
        if self.spark is not None and self.spark.isVisible():
            return
        if not self.avatar.isNull():
            s = min(self.height() - 26, 72)
            box = QRectF((self.width() - s) / 2, (self.height() - s) / 2, s, s)
            path = QPainterPath()
            path.addEllipse(box)
            p.setClipPath(path)
            p.drawPixmap(box, self.avatar, QRectF(self.avatar.rect()))
            return
        s = min(self.height() * 0.42, 44)
        icons.paint(p, self.icon, QRectF((self.width() - s) / 2, (self.height() - s) / 2, s, s), c('text3'))


# ---------------------------------------------------------------- 文件列表

class TgList(QTreeWidget):
    """频道里一类文件的列表：缩略图 + 标题 | 时长 | 大小 | 日期，每行可以勾选。
    按住 Shift 点勾选框：从上一次点的那行到这一行一起勾上 / 取消。"""

    ID = Qt.UserRole

    def __init__(self, card):
        super().__init__()
        self.card = card
        self.setObjectName('tgList')
        self.setColumnCount(4)
        self.setHeaderHidden(True)
        self.setRootIsDecorated(False)
        self.setUniformRowHeights(True)
        self.setIndentation(0)
        self.setIconSize(QSize(THUMB_W, THUMB_H))
        self.setSelectionMode(QTreeWidget.NoSelection)
        self.setFocusPolicy(Qt.NoFocus)
        self.setVerticalScrollMode(QTreeWidget.ScrollPerPixel)
        self.setTextElideMode(Qt.ElideRight)
        hd = self.header()
        hd.setStretchLastSection(False)
        hd.setSectionResizeMode(0, QHeaderView.Stretch)
        for col in (1, 2, 3):
            hd.setSectionResizeMode(col, QHeaderView.ResizeToContents)
        self.rows = {}              # ID → 行
        self._pending = []          # 还没加进列表的（一次很多时分批加）
        self._last = None           # 上一次点勾选框的那一行（Shift 连选用）
        self._bulk = False
        self.itemChanged.connect(self._changed)
        self.itemDoubleClicked.connect(self._double)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._menu)

    CHUNK = 150

    def reset_rows(self):
        # 不能叫 reset()：那是 Qt 的虚函数，clear() 重置模型时 Qt 会回头调用它，自己调自己没完没了（还跳过了 Qt 本来的 reset）
        self.clear()
        self.rows, self._pending, self._last = {}, [], None

    def add_items(self, items):
        """加入一批行。一次很多时（「全部扫描」两千多个，每行还要解码缩略图）分批加，每批之间让界面喘口气，不会卡住。"""
        busy = bool(self._pending)
        self._pending.extend(it for it in items if it['id'] not in self.rows)
        if not busy:
            self._add_chunk()

    def _add_chunk(self):
        if not shiboken6.isValid(self) or not self._pending:
            return
        items, self._pending = self._pending[:self.CHUNK], self._pending[self.CHUNK:]
        self.blockSignals(True)
        card = self.card
        for it in items:
            iid = it['id']
            if iid in self.rows:
                continue
            title = it.get('title') or it.get('name') or iid
            meta = item_meta(it)
            row = QTreeWidgetItem([title + (f'   {meta}' if meta else ''), fmt_dur(it.get('duration')), '',
                                   datetime.datetime.fromtimestamp(it.get('date') or 0).strftime('%Y-%m-%d')
                                   if it.get('date') else ''])
            row.setData(0, self.ID, iid)
            row.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
            row.setCheckState(0, Qt.Checked if iid in card.checked else Qt.Unchecked)
            row.setIcon(0, QIcon(card.thumb(it)))
            tip = it.get('caption') or title
            row.setToolTip(0, ui.plain_tip(f'{tip}\n\n保存为：{it.get("name", "")}'))
            for col in (1, 2, 3):
                row.setTextAlignment(col, int(Qt.AlignRight | Qt.AlignVCenter))
                row.setForeground(col, c('text3'))
            self.addTopLevelItem(row)
            self.rows[iid] = row
            self.mark(row, it)
        self.blockSignals(False)
        self.apply_filter(card.filter_text)
        if self._pending:
            QTimer.singleShot(0, self._add_chunk)

    def mark(self, row, it):
        """「已下载」「已加入下载」的行：灰色，大小那一栏写明。"""
        state = self.card.file_state(it)
        size = fmt_bytes(it.get('size') or -1)
        if state == 'done':
            row.setText(2, f'已下载 · {size}')
            row.setForeground(0, c('text3'))
            row.setForeground(2, c('ok'))
        elif state == 'queued':
            row.setText(2, f'已加入下载 · {size}')
            row.setForeground(0, c('text3'))
            row.setForeground(2, c('brand'))
        else:
            row.setText(2, size)
            row.setForeground(0, c('text'))
            row.setForeground(2, c('text3'))

    def refresh_marks(self, ids=None):
        """重新标「已下载」：ids 为 None 时整个列表都查（换了保存位置），否则只查这几行。"""
        self.blockSignals(True)
        for iid in (self.rows if ids is None else ids):
            row, it = self.rows.get(iid), self.card.by_id.get(iid)
            if row is not None and it:
                self.mark(row, it)
        self.blockSignals(False)

    def sync_checks(self):
        self.blockSignals(True)
        for iid, row in self.rows.items():
            row.setCheckState(0, Qt.Checked if iid in self.card.checked else Qt.Unchecked)
        self.blockSignals(False)

    def apply_filter(self, text):
        text = (text or '').strip().lower()
        for iid, row in self.rows.items():
            it = self.card.by_id.get(iid) or {}
            hay = ' '.join((it.get('title') or '', it.get('caption') or '', it.get('name') or '')).lower()
            row.setHidden(bool(text) and text not in hay)
        self.fit_height()

    def visible_ids(self):
        return [iid for iid, row in self.rows.items() if not row.isHidden()]

    def fit_height(self):
        n = sum(1 for row in self.rows.values() if not row.isHidden())
        self.setFixedHeight(min(max(n, 1), 9) * 46 + 12)

    def _changed(self, row, col):
        if col != 0 or self._bulk:
            return
        iid = row.data(0, self.ID)
        on = row.checkState(0) == Qt.Checked
        ids = [iid]
        mods = QApplication.keyboardModifiers()
        if mods & Qt.ShiftModifier and self._last is not None and shiboken6.isValid(self._last):
            a, b = self.indexOfTopLevelItem(self._last), self.indexOfTopLevelItem(row)
            if a >= 0 and b >= 0:
                lo, hi = min(a, b), max(a, b)
                ids = [self.topLevelItem(i).data(0, self.ID) for i in range(lo, hi + 1)
                       if not self.topLevelItem(i).isHidden()]
        self._last = row
        self.card.set_checked(ids, on)

    def _double(self, row, col):
        row.setCheckState(0, Qt.Unchecked if row.checkState(0) == Qt.Checked else Qt.Checked)

    def _menu(self, pos):
        row = self.itemAt(pos)
        if row is None:
            return
        it = self.card.by_id.get(row.data(0, self.ID))
        if not it:
            return
        m = ui.popup_menu(self.card.win)
        ic = lambda name: icons.icon(name, c('text2'))   # noqa: E731
        url = self.card.message_url(it)
        m.addAction(ic('check'), '只勾选这一个', lambda: self.card.only(it['id']))
        m.addSeparator()
        if url:
            m.addAction(ic('copy'), '复制消息链接', lambda: QGuiApplication.clipboard().setText(url))
            m.addAction(ic('external'), '在 Telegram 里打开', lambda: QDesktopServices.openUrl(QUrl(url)))
        if it.get('caption'):
            m.addAction(ic('copy'), '复制说明文字', lambda: QGuiApplication.clipboard().setText(it['caption']))
        path = self.card.file_path(it)
        if os.path.exists(path):
            m.addAction(ic('folder'), '打开所在文件夹', lambda: reveal(path))
        m.exec(self.viewport().mapToGlobal(pos))


# ---------------------------------------------------------------- 解析页：一个频道

class TgCard(Card):
    """解析页里的一个 Telegram 频道 / 群组（或其中的一条消息）。
    状态：opening 打开中 / login 要先登录 / error 出错 / list 显示文件。"""

    def __init__(self, win, link):
        super().__init__(radius=16)
        self.win, self.engine, self.link = win, win.pan, link
        self.provider = PROVIDER
        self.state, self.error = 'opening', ''
        self.res = None
        self.session = ''
        self.req = None
        self.scan_req = None
        self.scanning = ''          # 正在扫描的分类
        self.scan_all = False
        self.scan_note = ''
        self.items = {}             # 分类 → [文件]（按频道里从新到旧）
        self.by_id = {}
        self.scans = {}             # 分类 → {'loaded', 'total', 'done'}
        self.kind = ''
        self.checked = set()
        self.queued = set()         # 已经加入下载的
        self.filter_text = ''
        self.adding = False
        self._thumbs = {}
        self.save_dir = win.tg_save_dir('')
        self.list = None
        self.v = QVBoxLayout(self)
        self.v.setContentsMargins(14, 14, 16, 14)
        self.v.setSpacing(12)
        self.body = None
        self.lines = QVBoxLayout()      # 这个频道的下载进度（每点一次下载一行）
        self.lines.setSpacing(10)
        self.v.addLayout(self.lines)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(lambda pos: self._menu(self.mapToGlobal(pos)))

    @property
    def key(self):
        return link_key(self.link)

    @property
    def name(self):
        return NAME

    @property
    def title(self):
        return (self.res or {}).get('title') or self.link.get('url', '')

    def share_url(self):
        return self.link.get('url', '')

    def message_url(self, it):
        res = self.res or {}
        if res.get('kind') in PRIVATE_KINDS:
            return ''
        if res.get('username'):
            return f'https://t.me/{res["username"]}/{it["msgId"]}'
        if res.get('peerId'):
            return f'https://t.me/c/{res["peerId"]}/{it["msgId"]}'
        return ''

    # ---- 打开
    def open(self):
        self.close_share()
        self.state, self.error = 'opening', ''
        self.items, self.by_id, self.scans, self.checked = {}, {}, {}, set()
        self.render()
        self.win.tg_apply_proxy()
        self.req = self.engine.call('tgOpen', {'url': self.link.get('url', '')}, self._on_open)

    def _on_open(self, res, err):
        self.req = None
        if not shiboken6.isValid(self):
            if res and res.get('sessionId'):
                self.engine.call('tgClose', {'sessionId': res['sessionId']})
            return
        if err:
            need_login = error_code(err) in ('login_required', 'login_expired', 'api_required')
            self.state, self.error = ('login' if need_login else 'error'), err
        else:
            self.state, self.res, self.session = 'list', res, res.get('sessionId', '')
            self.save_dir = self.win.tg_save_dir(res.get('title') or '')
            counts = res.get('counts') or {}
            post = res.get('postItems') or []
            if post:
                self.items['post'] = post
                for it in post:
                    self.by_id[it['id']] = it
                    if self.file_state(it) != 'done':
                        self.checked.add(it['id'])
                self.scans['post'] = {'loaded': len(post), 'total': len(post), 'done': True}
                self.kind = 'post'
            else:
                self.kind = next((k for k in KINDS if counts.get(k)), 'video')
            self.win.tg_record_parse(self)
        self.render()
        self.win._update_res_label()
        if self.state == 'list' and self.kind != 'post' and (self.res.get('counts') or {}).get(self.kind):
            self.scan(self.kind, SCAN_BATCH)

    def close_share(self):
        for rid in (self.req, self.scan_req):
            if rid:
                self.engine.cancel(rid)
        self.req = self.scan_req = None
        self.scanning = ''
        if self.session:
            self.engine.call('tgClose', {'sessionId': self.session})
            self.session = ''

    # ---- 扫描
    def scan(self, kind, limit):
        if self.scan_req or not self.session or kind == 'post':
            return
        self.scanning, self.scan_all = kind, limit <= 0
        self.scan_note = ''

        def done(res, err):
            self.scan_req = None
            self.scanning = ''
            if not shiboken6.isValid(self):
                return
            if err:
                if error_code(err) == 'session_expired':
                    self.win.notify('打开太久了，已重新打开', 'error')
                    self.open()
                    return
                if error_code(err) != 'cancelled':
                    self.win.notify(f'扫描失败：{err}', 'error')
                self._update_scan_row()
                return
            new = []
            for it in res.get('items') or []:
                old = self.by_id.get(it['id'])
                if old is None:
                    self.by_id[it['id']] = it
                    new.append(it)
                else:
                    new.append(old)
            have = {it['id'] for it in self.items.get(kind, [])}
            self.items.setdefault(kind, []).extend(it for it in new if it['id'] not in have)
            self.scans[kind] = {'loaded': res.get('loaded', 0), 'total': res.get('total', 0), 'done': res.get('done')}
            if kind == self.kind and self.list is not None and shiboken6.isValid(self.list):
                self.list.add_items(new)
                self._update_empty()
            self._update_scan_row()
            self._update_summary()

        self.scan_req = self.engine.call('tgScan', {'sessionId': self.session, 'kind': kind, 'limit': max(0, limit)},
                                         done)
        self._update_scan_row()

    def stop_scan(self):
        if self.scan_req:
            self.engine.interrupt(self.scan_req)       # 已经扫到的还会返回
            self.scan_note = '正在停止…'
            self._update_scan_row()

    def on_scan_progress(self, d):
        if d.get('sessionId') != self.session or d.get('kind') != self.scanning:
            return
        n, total = d.get('loaded') or 0, d.get('total') or 0
        self.scan_note = f'正在扫描 {n} / {total}' if total else f'正在扫描 {n}'
        self._update_scan_row()

    # ---- 文件
    def thumb(self, it):
        iid = it['id']
        pm = self._thumbs.get(iid)
        if pm is None:
            src = pixmap_from_data_uri(it['thumb']) if it.get('thumb') else QPixmap()
            if src.isNull():
                name = it.get('name', '')
                icon = KIND_ICONS.get(it.get('kind'), 'file_text')
                if it.get('kind') == 'file':
                    from .pan_ui import file_icon
                    icon = file_icon(name)
                pm = _icon_tile(icon, THUMB_W, THUMB_H)
            else:
                pm = _rounded(src, THUMB_W, THUMB_H, 5)
            self._thumbs[iid] = pm
        return pm

    def file_path(self, it):
        return os.path.join(self.save_dir, it.get('name') or '')

    def file_state(self, it):
        """done：保存位置里已经有这个文件；queued：已经加入下载、还没下完。"""
        try:
            if it.get('name') and os.path.isfile(self.file_path(it)):
                return 'done'
        except OSError:
            pass
        return 'queued' if it['id'] in self.queued else ''

    def set_checked(self, ids, on):
        for iid in ids:
            if on:
                self.checked.add(iid)
            else:
                self.checked.discard(iid)
        if self.list is not None and len(ids) > 1:
            self.list.sync_checks()
        self._update_summary()

    def only(self, iid):
        self.checked = {iid}
        if self.list is not None:
            self.list.sync_checks()
        self._update_summary()

    def _set_all(self, on):
        if self.list is None:
            return
        ids = self.list.visible_ids()
        if on:
            ids = [i for i in ids if self.file_state(self.by_id.get(i, {'id': i})) != 'done']
        self.set_checked(ids, on)
        self.list.sync_checks()

    def picked(self):
        """勾选的文件（按分类、频道里的顺序）。"""
        out, seen = [], set()
        for kind in ('post',) + KINDS:
            for it in self.items.get(kind, []):
                if it['id'] in self.checked and it['id'] not in seen:
                    seen.add(it['id'])
                    out.append(it)
        return out

    # ---- 界面
    def render(self):
        body = _clear()
        v = QVBoxLayout(body)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(12)
        top = QHBoxLayout()
        top.setSpacing(16)
        self.tile = TgTile()
        top.addWidget(self.tile, 0, Qt.AlignTop)
        col = QVBoxLayout()
        col.setSpacing(7)
        top.addLayout(col, 1)
        v.addLayout(top)
        self.list = None
        if self.state == 'list':
            self._render_list(v, col)
        else:
            url = self.link.get('url', '')
            title = ElidedLabel(url, 'cardTitleDim')
            col.addWidget(title)
            line = QHBoxLayout()
            line.setSpacing(8)
            line.addWidget(PlatformTag(NAME), 0, Qt.AlignTop if self.state == 'error' else Qt.Alignment())
            act = QHBoxLayout()
            act.setSpacing(6)
            act.addStretch(1)
            if self.state == 'opening':
                self.tile.set_busy(True)
                line.addWidget(_label('正在打开…', 'meta'))
                line.addStretch(1)
                col.addLayout(line)
                col.addStretch(1)
                act.addWidget(_button('移除', self.remove, 'ghost'))
            elif self.state == 'login':
                line.addWidget(_label('要先登录 Telegram 才能读取（公开频道也要）', 'meta'))
                line.addStretch(1)
                col.addLayout(line)
                if self.error and error_code(self.error) != 'login_required':
                    col.addWidget(_label(self.error, 'metaError', wrap=True))
                col.addStretch(1)
                act.addWidget(_button('移除', self.remove, 'ghost'))
                act.addWidget(_button('登录 Telegram', lambda: self.win.tg_login(self.open), 'primary', icon='user'))
            else:
                ic = QLabel()
                ic.setPixmap(icons.pixmap('alert', c('err'), 15))
                line.addWidget(ic, 0, Qt.AlignTop)
                line.addWidget(_label(self.error, 'metaError', wrap=True), 1)      # 一行放不下就换行，别截断
                col.addLayout(line)
                col.addStretch(1)
                act.addWidget(_button('移除', self.remove, 'ghost'))
                act.addWidget(_button('重试', lambda: self.open(), icon='refresh'))
            col.addLayout(act)
        self._set_body(body)

    def _render_list(self, v, col):
        res = self.res or {}
        if res.get('kind') == 'saved':
            self.tile.icon = 'bookmark'
        self.tile.set_avatar(res.get('avatar') or '')
        t = ElidedLabel(self.title, 'cardTitle')
        t.set_full_text(self.title, self.title + ('' if res.get('kind') == 'saved' else f'\n{res.get("url", "")}'))
        col.addWidget(t)
        line = QHBoxLayout()
        line.setSpacing(6)
        line.addWidget(PlatformTag(NAME))
        bits = [peer_label(res.get('kind'), res.get('username'))]
        if res.get('members'):
            bits.append(f'{fmt_count(res["members"])} ' + ('订阅者' if res.get('kind') == 'channel' else '成员'))
        if res.get('username'):
            bits.append('@' + res['username'])
        line.addWidget(ElidedLabel(' · '.join(bits), 'meta'), 1)
        col.addLayout(line)
        counts = res.get('counts') or {}
        cbits = [f'{KIND_NAMES[k]} {counts[k]}' for k in KINDS if counts.get(k)]
        about = res.get('about') or ''
        sub = ElidedLabel(' · '.join(cbits) + (f'　{about}' if about else '') if cbits else
                          (about or '这里没有视频、音频或文件'), 'meta')
        sub.set_full_text(sub._full, (' · '.join(cbits) + ('\n\n' + about if about else '')) or about)
        col.addWidget(sub)
        if res.get('postError'):
            col.addWidget(_label(f'链接里的那条消息：{res["postError"]}', 'metaError', wrap=True))
        col.addStretch(1)
        if res.get('note'):             # 机器人还没把文件发来、收藏夹是空的：告诉用户先去 Telegram 里做什么
            note = QHBoxLayout()
            note.setSpacing(12)
            note.addWidget(_label(res['note'], 'metaStrong', wrap=True), 1)
            note.addWidget(_button('重新打开', self.open, icon='refresh'), 0, Qt.AlignTop)
            v.addLayout(note)

        # 分类
        tabs = QHBoxLayout()
        tabs.setSpacing(6)
        self.tab_btns = {}
        kinds = (['post'] if self.items.get('post') else []) + [k for k in KINDS if counts.get(k)]
        for k in kinds:
            n = len(self.items['post']) if k == 'post' else counts.get(k, 0)
            b = Chip(f'{KIND_NAMES[k]} {fmt_count(n)}', checkable=True, height=30)
            b.setChecked(k == self.kind)
            b.clicked.connect(lambda _=False, kk=k: self._switch(kk))
            tabs.addWidget(b)
            self.tab_btns[k] = b
        tabs.addStretch(1)
        if kinds:
            v.addLayout(tabs)

        # 全选 + 筛选
        head_w = _clear()
        head = QHBoxLayout(head_w)
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(8)
        self.all_box = QCheckBox('全选')
        self.all_box.setToolTip('勾选下面列出的全部（筛选后只勾选筛选出来的）。按住 Shift 点勾选框可以连续勾选')
        self.all_box.clicked.connect(self._set_all)
        head.addWidget(self.all_box)
        self.filter_edit = QLineEdit(self.filter_text)
        self.filter_edit.setPlaceholderText('筛选：标题、说明文字里的字')
        self.filter_edit.setClearButtonEnabled(True)
        self.filter_edit.setFixedWidth(240)
        self.filter_edit.textChanged.connect(self._filter)
        head.addWidget(self.filter_edit)
        head.addStretch(1)
        self.sum_label = _label('', 'meta')
        head.addWidget(self.sum_label)
        v.addWidget(head_w)
        if not kinds:
            head_w.hide()

        self.list = TgList(self)
        self.list.add_items(self.items.get(self.kind, []))
        v.addWidget(self.list)
        self.empty_label = _label('', 'meta')
        self.empty_label.setAlignment(Qt.AlignCenter)
        v.addWidget(self.empty_label)
        if not kinds:
            self.list.hide()

        # 扫描
        scan = QHBoxLayout()
        scan.setSpacing(6)
        self.more_btn = _button('', lambda: self.scan(self.kind, SCAN_BATCH), icon='refresh')
        self.all_btn = _button('', self._scan_all_clicked)
        self.stop_btn = _button('停止扫描', self.stop_scan, 'ghost')
        self.scan_label = _label('', 'meta')
        scan.addWidget(self.more_btn)
        scan.addWidget(self.all_btn)
        scan.addWidget(self.stop_btn)
        scan.addWidget(self.scan_label)
        scan.addStretch(1)
        self.scan_w = _clear()
        self.scan_w.setLayout(scan)
        v.addWidget(self.scan_w)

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
        self._update_scan_row()
        self._update_empty()
        self._update_summary()

    def _switch(self, kind):
        if kind == self.kind:
            self.tab_btns[kind].setChecked(True)
            return
        self.kind = kind
        for k, b in self.tab_btns.items():
            b.setChecked(k == kind)
        if self.list is not None:
            self.list.reset_rows()
            self.list.add_items(self.items.get(kind, []))
        self._update_scan_row()
        self._update_empty()
        self._update_summary()
        if kind != 'post' and kind not in self.scans and not self.scan_req:
            self.scan(kind, SCAN_BATCH)

    def _filter(self, text):
        self.filter_text = text
        if self.list is not None:
            self.list.apply_filter(text)
        self._update_summary()

    def _scan_all_clicked(self):
        st = self.scans.get(self.kind) or {}
        left = max(0, (st.get('total') or (self.res or {}).get('counts', {}).get(self.kind, 0)) - (st.get('loaded') or 0))
        if left > 3000:
            secs = left // 90 + 5      # 实测约每秒 100 个
            took = f'{secs} 秒' if secs < 90 else f'{(secs + 59) // 60} 分钟'
            if not ui.confirm(self.win, f'扫描剩下的 {left} 个{KIND_NAMES.get(self.kind, "")}？',
                              f'大约要 {took}，可以随时点「停止扫描」，已经扫到的会保留。', ok='全部扫描'):
                return
        self.scan(self.kind, 0)

    def _update_scan_row(self):
        if self.list is None or not shiboken6.isValid(self.scan_w):
            return
        kind = self.kind
        st = self.scans.get(kind) or {}
        total = st.get('total') or (self.res or {}).get('counts', {}).get(kind, 0)
        loaded = st.get('loaded') or 0
        busy = bool(self.scan_req)
        left = max(0, total - loaded)
        done = kind == 'post' or st.get('done') or (st and left == 0)
        self.scan_w.setVisible(kind != 'post' and bool(total))
        self.more_btn.setVisible(not busy and not done)
        self.all_btn.setVisible(not busy and not done and left > SCAN_BATCH)
        self.stop_btn.setVisible(busy)
        self.more_btn.setText(f'继续扫描 {min(SCAN_BATCH, left) or SCAN_BATCH} 个')
        self.all_btn.setText(f'全部扫描（还有 {left} 个）')
        if busy:
            what = KIND_NAMES.get(self.scanning, '')
            self.scan_label.setText(self.scan_note or f'正在扫描{what}…')
        elif done:
            self.scan_label.setText(f'已扫描全部 {loaded} 个' if loaded else '')
        else:
            self.scan_label.setText(f'已扫描 {loaded} / {total}（从最新的开始）')

    def _update_empty(self):
        if self.list is None:
            return
        n = len(self.items.get(self.kind, []))
        st = self.scans.get(self.kind) or {}
        if n:
            self.empty_label.hide()
            self.list.show()
            return
        self.list.hide()
        if self.scan_req:
            self.empty_label.setText('正在扫描…')
        elif st.get('done'):
            self.empty_label.setText(f'没有找到可以下载的{KIND_NAMES.get(self.kind, "文件")}')
        else:
            self.empty_label.setText('')
        self.empty_label.setVisible(bool(self.empty_label.text()))

    def _update_summary(self):
        if self.list is None or not shiboken6.isValid(self.list):
            return
        picked = self.picked()
        size = sum(max(0, it.get('size') or 0) for it in picked)
        self.sum_label.setText(f'已选 {len(picked)} 个（{fmt_bytes(size)}）' if picked else '还没有勾选')
        vis = self.list.visible_ids()
        self.all_box.setChecked(bool(vis) and all(i in self.checked for i in vis))
        self.dl_btn.setEnabled(bool(picked) and not self.adding)
        self.dl_btn.setText(f'下载 {len(picked)} 个' if len(picked) > 1 else '下载')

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

    def _update_folder_btn(self):
        d = self.save_dir
        self.folder_btn.setText(os.path.basename(d.rstrip('\\/')) or d)
        self.folder_btn.setToolTip(ui.plain_tip(f'保存到：{d}'))

    def _folder_menu(self):
        ui.folder_menu(self.win, self.folder_btn, self.save_dir, self._open_dir,
                       self._choose_dir, self._set_dir)

    def _open_dir(self):
        os.makedirs(self.save_dir, exist_ok=True)
        reveal(self.save_dir)

    def _choose_dir(self):
        d = QFileDialog.getExistingDirectory(self.win, '选择保存位置', self.save_dir)
        if d:
            self._set_dir(os.path.normpath(d))

    def _set_dir(self, d):
        if ui.use_folder(self.win, d):
            self.save_dir = d
            self._update_folder_btn()
            if self.list is not None:
                self.list.refresh_marks()

    def _menu(self, pos):
        m = ui.popup_menu(self.win)
        ic = lambda name: icons.icon(name, c('text2'))   # noqa: E731
        res = self.res or {}
        url = res.get('url') or self.link.get('url', '')
        if url != SAVED_URL:            # 收藏夹没有链接
            m.addAction(ic('copy'), '复制链接', lambda: QGuiApplication.clipboard().setText(url))
            m.addAction(ic('external'), '在 Telegram 里打开', lambda: QDesktopServices.openUrl(QUrl(url)))
        if self.state == 'list':
            if self.items.get('post') and any((res.get('counts') or {}).values()) and 'post' in self.tab_btns:
                m.addAction(ic('refresh'), '扫描整个频道', lambda: self._switch(next(
                    (k for k in KINDS if (res.get('counts') or {}).get(k)), 'video')))
            m.addAction(ic('refresh'), '重新打开', lambda: self.open())
        m.addSeparator()
        m.addAction(ic('trash'), '移除', self.remove)
        m.exec(pos)

    # ---- 下载
    def download(self, *, repeat=''):
        if self.adding:
            return
        picked = self.picked()
        if not picked:
            self.win.notify('还没有勾选要下载的文件', 'error')
            return
        done_before = [it for it in picked if self.file_state(it) == 'done']
        if not repeat and done_before and len(done_before) == len(picked):
            if not ui.confirm(self.win, '这些文件已经下载过了', f'保存位置里已经有这 {len(picked)} 个文件，'
                              '再下载会另存一份（文件名后面加编号）。', ok='仍然下载'):
                return
        self.adding = True
        self.dl_btn.setEnabled(False)
        self.add_label.setText('正在添加…')
        if len(picked) == 1:
            title = picked[0].get('title') or picked[0].get('name')
        else:
            title = f'{self.title} · {len(picked)} 个文件'
        save_dir = self.save_dir
        owner = self.win.cloud_account() if self.win.cloud_wanted() else ''
        ids = [it['id'] for it in picked]

        def done(r, err):
            if shiboken6.isValid(self):
                self.adding = False
                self.add_label.setText('')
            if err:
                if error_code(err) == 'session_expired' and shiboken6.isValid(self):
                    self.win.notify('打开太久了，已重新打开，请重新勾选后再点下载', 'error')
                    self.open()
                else:
                    self.win.notify(f'未能确认添加：{err}', 'error')
                if shiboken6.isValid(self):
                    self._update_summary()
                return
            if r.get('duplicate'):
                if shiboken6.isValid(self):
                    self._update_summary()
                _repeat_download(self, r['duplicate'])
                return
            added = r.get('added') or []
            errors = r.get('errors') or []
            if added:
                link = {'id': str((self.res or {}).get('peerId') or ''), 'url': self.share_url()}
                if not self.win.pan_new_batch(self if shiboken6.isValid(self) else None, PROVIDER, link, '', title,
                                              save_dir, added, owner=owner):
                    if shiboken6.isValid(self):
                        self._update_summary()
                    return
                self.win.notify(f'已开始下载 {len(added)} 个文件' + (f'，{len(errors)} 个没加进去' if errors else ''),
                                'ok' if not errors else 'error')
                if shiboken6.isValid(self):
                    self.queued.update(ids)
                    self.checked.difference_update(ids)
                    if self.list is not None:
                        self.list.sync_checks()
                        self.list.refresh_marks(ids)
            else:
                self.win.notify('没有加入任何文件' + (f'：{errors[0]}' if errors else ''), 'error')
            for e in errors[:20]:
                log.warning('Telegram 文件加入失败：%s', e)
            if shiboken6.isValid(self):
                self._update_summary()

        params = {'sessionId': self.session, 'ids': ids, 'saveDir': save_dir, 'repeatBatch': repeat}
        self.req = self.engine.call('tgDownload', params, done)

    def on_tasks_done(self):
        """下载完成后刷新「已下载」标记（只查加入过下载的那几行）。"""
        if self.list is not None and shiboken6.isValid(self.list):
            self.list.refresh_marks(list(self.queued))

    def remove(self):
        self.win.tg_remove_card(self)


# ---------------------------------------------------------------- 登录

class _LoginPage(QWidget):
    """登录窗口里的一页。QStackedLayout 算高度（heightForWidth）时会把所有页都问一遍、取最高的，
    不看 _fit_stack 设的 Ignored：页里有自动换行的文字时，每一页都被撑到二维码页那么高，下面空一大块。
    所以不是当前页（Ignored）时不参与。"""

    def __init__(self):
        super().__init__()
        self.setObjectName('clear')

    def heightForWidth(self, w):
        if self.sizePolicy().verticalPolicy() == QSizePolicy.Ignored:
            return -1
        return super().heightForWidth(w)


class TgLoginDialog(QDialog):
    """登录 Telegram：扫码（手机上的 Telegram → 设置 → 设备 → 连接桌面设备）或手机号 + 验证码，
    开了两步验证的再输入密码。exec() 返回真表示登录成功（账号在 self.user）。"""

    VIA = {'app': '验证码已发到这个号码已经登录的 Telegram App 里（不是短信），请在 App 里查看',
           'sms': '验证码已通过短信发到这个手机号', 'call': 'Telegram 会打电话告诉你验证码',
           'flashcall': 'Telegram 会打一个电话，验证码是来电号码的后几位', 'missedcall': 'Telegram 会打一个电话，验证码是来电号码的后几位',
           'email': '验证码已发到这个账号绑定的邮箱', 'fragment': '验证码已发到 Fragment 的匿名号码'}

    def __init__(self, parent, engine, status=None):
        super().__init__(parent)
        self.engine = engine
        self.status_info = status or {}
        self.user = None
        self.mode = 'qr'
        self.qr_seq = -1
        self._poll_req = None
        self.setWindowTitle('登录 Telegram')
        v = QVBoxLayout(self)
        v.setContentsMargins(26, 22, 26, 18)
        v.setSpacing(10)
        v.addWidget(_label('登录 Telegram', 'sectionTitle'))
        self.tabs_w = _clear()
        tabs = QHBoxLayout(self.tabs_w)
        tabs.setContentsMargins(0, 0, 0, 0)
        tabs.setSpacing(6)
        self.tab_qr = Chip('扫码登录', checkable=True, height=30)
        self.tab_phone = Chip('手机号登录', checkable=True, height=30)
        self.tab_qr.clicked.connect(lambda: self._mode('qr'))
        self.tab_phone.clicked.connect(lambda: self._mode('phone'))
        tabs.addWidget(self.tab_qr)
        tabs.addWidget(self.tab_phone)
        tabs.addStretch(1)
        v.addWidget(self.tabs_w)
        self.stack = QStackedWidget()
        self.stack.currentChanged.connect(self._fit_stack)
        v.addWidget(self.stack)
        self.stack.addWidget(self._qr_page())
        self.stack.addWidget(self._phone_page())
        self.stack.addWidget(self._password_page())
        self.stack.addWidget(self._api_page())
        self._fit_stack(self.stack.currentIndex())     # 后加的几页也设好（当前页没变时不会再触发 currentChanged）
        self.status = _label('', 'meta', wrap=True)
        v.addWidget(self.status)
        note = _label('登录信息加密保存在本机（只有当前 Windows 用户能解开），只用来读取你打开的频道和下载里面的文件，'
                      '不会发消息、不会改动你的账号。在 Telegram 的「设备」里可以看到并随时退出这次登录。', 'hint', wrap=True)
        v.addWidget(note)
        btns = QHBoxLayout()
        self.api_btn = _button('API 凭据…', lambda: self._show_api(), 'ghost')
        btns.addWidget(self.api_btn)
        btns.addStretch(1)
        self.retry_btn = _button('重试', self._restart, icon='refresh')
        self.retry_btn.hide()
        btns.addWidget(self.retry_btn)
        btns.addWidget(_button('取消', self.reject))
        v.addLayout(btns)
        self.setMinimumWidth(460)
        self.timer = QTimer(self, interval=1000)
        self.timer.timeout.connect(self._poll)
        if not self.status_info.get('hasApi'):
            self._show_api()
        else:
            self._mode('qr')

    def sizeHint(self):
        # adjustSize 按 sizeHint 的宽度算自动换行文字的高度；这个宽度比窗口最小宽度窄，文字会多算几行，下面多出空白
        return super().sizeHint().expandedTo(QSize(self.minimumWidth(), 0))

    def event(self, e):
        # 内容变多（出现验证码那一段、状态文字变长）时窗口跟着长高：有自动换行的文字时 Qt 不会自己把窗口撑够高。
        # 只长不缩；换页时 _fit_stack 再按当前这一页定高度
        r = super().event(e)
        if e.type() == QEvent.LayoutRequest and self.layout() is not None:
            h = self.layout().totalHeightForWidth(self.width())
            if h > self.height():
                self.resize(self.width(), h)
        return r

    def _fit_stack(self, idx):
        """窗口按当前这一页的高度来（不然所有页都按最高的二维码页留空）。"""
        for i in range(self.stack.count()):
            pol = QSizePolicy.Preferred if i == idx else QSizePolicy.Ignored
            self.stack.widget(i).setSizePolicy(pol, pol)
        self.stack.adjustSize()
        QTimer.singleShot(0, lambda: shiboken6.isValid(self) and self.adjustSize())

    # ---- 页面
    def _qr_page(self):
        w = _LoginPage()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 4, 0, 0)
        v.setSpacing(8)
        v.addWidget(_label('打开手机上的 Telegram → 设置 → 设备 → 连接桌面设备，扫描下面的二维码。', 'rowDesc', wrap=True))
        self.qr_img = QLabel()
        self.qr_img.setFixedSize(232, 232)
        self.qr_img.setAlignment(Qt.AlignCenter)
        self.qr_img.setStyleSheet('background: #ffffff; border-radius: 12px;')      # 二维码一直白底，深色模式也扫得出
        v.addWidget(self.qr_img, 0, Qt.AlignHCenter)
        return w

    def _phone_page(self):
        w = _LoginPage()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 4, 0, 0)
        v.setSpacing(8)
        v.addWidget(_label('手机号（带国家代码；中国大陆的 11 位号码可以直接填）', 'rowDesc', wrap=True))
        # 有人以为要填手机短信里的验证码：发验证码之前就说清楚
        v.addWidget(_label('验证码一般不是短信：Telegram 会把它发到你已经登录的 Telegram App 里（一条来自官方账号「Telegram」的消息），去 App 里看', 'rowDesc', wrap=True))
        row = QHBoxLayout()
        row.setSpacing(6)
        self.phone = QLineEdit()
        self.phone.setPlaceholderText('+86 138 0000 0000')
        self.phone.returnPressed.connect(self._send_code)
        row.addWidget(self.phone, 1)
        self.send_btn = _button('发送验证码', self._send_code, 'primary')
        row.addWidget(self.send_btn)
        v.addLayout(row)
        self.code_w = _clear()
        cv = QVBoxLayout(self.code_w)
        cv.setContentsMargins(0, 6, 0, 0)
        cv.setSpacing(6)
        self.code_hint = _label('', 'rowDesc', wrap=True)
        cv.addWidget(self.code_hint)
        crow = QHBoxLayout()
        crow.setSpacing(6)
        self.code = QLineEdit()
        self.code.setPlaceholderText('验证码')
        self.code.setMaxLength(16)
        self.code.returnPressed.connect(self._sign_in)
        crow.addWidget(self.code, 1)
        self.resend_btn = _button('重新发送', self._resend, 'ghost')
        crow.addWidget(self.resend_btn)
        self.signin_btn = _button('登录', self._sign_in, 'primary')
        crow.addWidget(self.signin_btn)
        cv.addLayout(crow)
        self.code_w.hide()
        v.addWidget(self.code_w)
        v.addStretch(1)
        return w

    def _password_page(self):
        w = _LoginPage()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 4, 0, 0)
        v.setSpacing(8)
        self.pw_hint = _label('', 'rowDesc', wrap=True)
        v.addWidget(self.pw_hint)
        row = QHBoxLayout()
        row.setSpacing(6)
        self.pw = QLineEdit()
        self.pw.setEchoMode(QLineEdit.Password)
        self.pw.setPlaceholderText('两步验证密码')
        self.pw.returnPressed.connect(self._password)
        row.addWidget(self.pw, 1)
        self.pw_btn = _button('确定', self._password, 'primary')
        row.addWidget(self.pw_btn)
        v.addLayout(row)
        v.addStretch(1)
        return w

    def _api_page(self):
        w = _LoginPage()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 4, 0, 0)
        v.setSpacing(8)
        self.api_intro = _label('', 'rowDesc', wrap=True)
        v.addWidget(self.api_intro)
        row = QHBoxLayout()
        row.setSpacing(6)
        self.api_id = QLineEdit()
        self.api_id.setPlaceholderText('api_id（数字）')
        self.api_id.setFixedWidth(130)
        self.api_hash = QLineEdit()
        self.api_hash.setPlaceholderText('api_hash（32 位）')
        row.addWidget(self.api_id)
        row.addWidget(self.api_hash, 1)
        v.addLayout(row)
        row2 = QHBoxLayout()
        row2.setSpacing(6)
        row2.addWidget(_button('打开 my.telegram.org', lambda: QDesktopServices.openUrl(QUrl(MY_TELEGRAM)),
                               icon='external'))
        row2.addStretch(1)
        self.api_reset_btn = _button('改回用内置的', lambda: self._save_api(True), 'ghost')
        row2.addWidget(self.api_reset_btn)
        row2.addWidget(_button('保存', self._save_api, 'primary'))
        v.addLayout(row2)
        v.addStretch(1)
        return w

    def _show_api(self):
        self.timer.stop()
        self.engine.call('tgCancelLogin')
        st = self.status_info
        builtin = st.get('builtinApi')
        self.api_intro.setText(
            ('软件里已经内置了 API 凭据，一般不用改。' if builtin else
             'Telegram 要求每个软件用自己的「API 凭据」登录，这个版本的软件里没有内置，需要你申请一个（免费，大约 2 分钟）：') +
            '\n打开 my.telegram.org，用 Telegram 手机号登录（验证码发到 Telegram App 里）→ API development tools → '
            '应用名随便填（如 Link Downloader），平台选 Desktop → 复制 api_id 和 api_hash 填到下面。\n'
            '换 API 凭据后要重新登录。')
        if st.get('customApi') and st.get('apiId'):
            self.api_id.setText(str(st['apiId']))
        self.api_reset_btn.setVisible(bool(builtin and st.get('customApi')))
        self.tabs_w.hide()
        self.retry_btn.hide()
        self.stack.setCurrentIndex(3)
        self.status.setText('')

    def _save_api(self, reset=False):
        if reset:
            params = {'apiId': 0, 'apiHash': ''}
        else:
            try:
                aid = int(self.api_id.text().strip())
            except ValueError:
                self.status.setText('api_id 应该是一串数字')
                return
            params = {'apiId': aid, 'apiHash': self.api_hash.text().strip()}

        def done(res, err):
            if not shiboken6.isValid(self):
                return
            if err:
                self.status.setText(err)
                return
            self.status_info = res or {}
            self.api_hash.clear()
            if self.status_info.get('hasApi'):
                self._mode('qr')
            else:
                self.status.setText('还没有可用的 API 凭据')
        self.engine.call('tgSetApi', params, done)

    def _mode(self, mode):
        self.mode = mode
        self.tabs_w.show()
        self.tab_qr.setChecked(mode == 'qr')
        self.tab_phone.setChecked(mode == 'phone')
        self.retry_btn.hide()
        self.status.setText('')
        if mode == 'qr':
            self.stack.setCurrentIndex(0)
            self._start_qr()
        else:
            self.timer.stop()
            self.engine.call('tgCancelLogin')
            self.stack.setCurrentIndex(1)
            self.code_w.hide()
            self.send_btn.setEnabled(True)
            QTimer.singleShot(0, lambda: shiboken6.isValid(self.phone) and self.phone.setFocus())

    def _restart(self):
        self.retry_btn.hide()
        if self.mode == 'qr':
            self._start_qr()
        else:
            self._mode('phone')

    # ---- 扫码
    def _start_qr(self):
        self.timer.stop()
        self.qr_seq = -1
        self.qr_img.clear()
        self.status.setText('正在连接 Telegram…')

        def done(res, err):
            if not shiboken6.isValid(self) or self.mode != 'qr':
                return
            if err:
                self.status.setText(f'获取二维码失败：{err}')
                self.retry_btn.show()
                return
            self._apply(res)
            self.timer.start()
        self.engine.call('tgLoginQR', None, done)

    # ---- 手机号
    def _send_code(self):
        phone = self.phone.text().strip()
        if not phone:
            self.status.setText('请输入手机号')
            return
        self.send_btn.setEnabled(False)
        self.status.setText('正在发送验证码…')

        def done(res, err):
            if not shiboken6.isValid(self):
                return
            self.send_btn.setEnabled(True)
            if err:
                self.status.setText(err)
                return
            self._apply(res)
            self.timer.start()
        self.engine.call('tgSendCode', {'phone': phone}, done)

    def _resend(self):
        self.resend_btn.setEnabled(False)

        def done(res, err):
            if not shiboken6.isValid(self):
                return
            if err:
                self.status.setText(err)
                self.resend_btn.setEnabled(True)
                return
            self._apply(res)
        self.engine.call('tgResendCode', None, done)

    def _sign_in(self):
        code = self.code.text().strip()
        if not code:
            return
        self.signin_btn.setEnabled(False)
        self.status.setText('正在登录…')

        def done(res, err):
            if not shiboken6.isValid(self):
                return
            self.signin_btn.setEnabled(True)
            if err:
                self.status.setText(err)
                return
            self._apply(res)
        self.engine.call('tgSignIn', {'code': code}, done)

    # ---- 两步验证
    def _password(self):
        pw = self.pw.text()
        if not pw:
            return
        self.pw_btn.setEnabled(False)
        self.status.setText('正在验证密码…')

        def done(res, err):
            if not shiboken6.isValid(self):
                return
            self.pw_btn.setEnabled(True)
            if err:
                self.status.setText(err)
                self.pw.selectAll()
                return
            self.pw.clear()
            self._apply(res)
        self.engine.call('tgPassword', {'password': pw}, done)

    # ---- 状态
    def _poll(self):
        if self._poll_req is not None:
            return

        def done(res, err):
            self._poll_req = None
            if not shiboken6.isValid(self) or not self.isVisible() or err or not res:
                return
            self._apply(res)
        self._poll_req = self.engine.call('tgLoginState', None, done)

    def _apply(self, st):
        stage = st.get('stage')
        if stage == 'qr':
            if st.get('qrSeq') != self.qr_seq:
                self.qr_seq = st.get('qrSeq')
                pm = pixmap_from_data_uri(st.get('qrImage', ''))
                if not pm.isNull():
                    self.qr_img.setPixmap(pm.scaled(212, 212, Qt.KeepAspectRatio, Qt.FastTransformation))
            left = st.get('expiresIn') or 0
            self.status.setText('等待扫码…' + (f'（{left} 秒后自动换一个新的二维码）' if left else ''))
        elif stage == 'code':
            self.code_w.show()
            via = st.get('codeVia') or 'app'
            hint = self.VIA.get(via, '验证码已发出')
            if st.get('codeLen'):
                hint += f'（{st["codeLen"]} 位）'
            self.code_hint.setText(hint)
            nxt = {'sms': '改发短信', 'call': '改打电话', 'fragment': '改发到 Fragment'}.get(st.get('nextVia') or '')
            self.resend_btn.setText(nxt or '重新发送')
            self.resend_btn.setVisible(bool(st.get('nextVia')))
            self.resend_btn.setEnabled(True)
            if not self.code.hasFocus():
                self.code.setFocus()
            self.status.setText('')
        elif stage == 'password':
            self.tabs_w.hide()
            if self.stack.currentIndex() != 2:
                self.stack.setCurrentIndex(2)
                QTimer.singleShot(0, lambda: shiboken6.isValid(self.pw) and self.pw.setFocus())
            hint = st.get('hint') or ''
            self.pw_hint.setText('这个账号开了两步验证，请输入你设置的密码' + (f'（密码提示：{hint}）' if hint else '') + '。')
            if self.status.text().startswith('等待扫码'):
                self.status.setText('')
        elif stage == 'done':
            self.timer.stop()
            self.user = st.get('user') or {}
            self.accept()
        elif stage == 'error':
            self.timer.stop()
            self.status.setText(st.get('error') or '登录失败')
            self.retry_btn.show()

    def done(self, r):
        self.timer.stop()
        if self._poll_req is not None:
            self.engine.cancel(self._poll_req)
            self._poll_req = None
        if not r:
            self.engine.call('tgCancelLogin')
        super().done(r)


# ---------------------------------------------------------------- 我的 Telegram 对话

class TgPickerDialog(QDialog):
    """列出收藏夹、这个账号加入的频道和群组（私有的也在里面）、用过的机器人，选几个打开。exec() 返回真时 self.urls 是选中的链接。"""

    def __init__(self, parent, engine):
        super().__init__(parent)
        self.engine = engine
        self.urls = []
        self.dialogs = []
        self.setWindowTitle('我的 Telegram 对话')
        v = QVBoxLayout(self)
        v.setContentsMargins(24, 20, 24, 18)
        v.setSpacing(10)
        v.addWidget(_label('我的 Telegram 对话', 'sectionTitle'))
        v.addWidget(_label('频道、群组、用过的机器人和收藏夹（Saved Messages）都在这里，勾选后点「打开」。\n'
                           '和朋友的私聊不在这里：想下载里面的文件，先在 Telegram 里转发到收藏夹。', 'rowDesc', wrap=True))
        self.search = QLineEdit()
        self.search.setPlaceholderText('搜索名称或 @用户名')
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter)
        v.addWidget(self.search)
        self.tree = QTreeWidget()
        self.tree.setObjectName('tgList')
        self.tree.setColumnCount(2)
        self.tree.setHeaderHidden(True)
        self.tree.setRootIsDecorated(False)
        self.tree.setIndentation(0)
        self.tree.setUniformRowHeights(True)
        self.tree.setIconSize(QSize(32, 32))
        self.tree.setSelectionMode(QTreeWidget.NoSelection)
        self.tree.setFocusPolicy(Qt.NoFocus)
        hd = self.tree.header()
        hd.setStretchLastSection(False)
        hd.setSectionResizeMode(0, QHeaderView.Stretch)
        hd.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.tree.itemChanged.connect(lambda *_: self._update())
        self.tree.itemDoubleClicked.connect(self._double)
        self.tree.setMinimumHeight(420)
        v.addWidget(self.tree, 1)
        self.status = _label('正在读取…', 'meta')
        v.addWidget(self.status)
        btns = QHBoxLayout()
        btns.addStretch(1)
        btns.addWidget(_button('取消', self.reject))
        self.ok_btn = _button('打开', self.accept, 'primary')
        self.ok_btn.setEnabled(False)
        btns.addWidget(self.ok_btn)
        v.addLayout(btns)
        self.resize(620, 640)
        self.engine.call('tgDialogs', None, self._loaded)

    def _loaded(self, res, err):
        if not shiboken6.isValid(self):
            return
        if err:
            self.status.setText(f'读取失败：{err}')
            return
        self.dialogs = res or []
        self.tree.blockSignals(True)
        for d in self.dialogs:
            meta = [peer_label(d.get('kind'), d.get('username'))]
            if d.get('members'):
                meta.append(f'{fmt_count(d["members"])} 人')
            if d.get('username'):
                meta.append('@' + d['username'])
            row = QTreeWidgetItem([d.get('title') or '', ' · '.join(meta)])
            row.setData(0, Qt.UserRole, d.get('url'))
            row.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
            row.setCheckState(0, Qt.Unchecked)
            pm = pixmap_from_data_uri(d['avatar']) if d.get('avatar') else QPixmap()
            row.setIcon(0, QIcon(_rounded(pm, 32, 32, 16) if not pm.isNull() else
                                 _icon_tile('bookmark' if d.get('kind') == 'saved' else 'brand_telegram', 32, 32)))
            row.setForeground(1, c('text3'))
            self.tree.addTopLevelItem(row)
        self.tree.blockSignals(False)
        self.status.setText(f'共 {len(self.dialogs)} 个')
        self.search.setFocus()

    def _filter(self, text):
        text = text.strip().lower().lstrip('@')
        for i in range(self.tree.topLevelItemCount()):
            row = self.tree.topLevelItem(i)
            row.setHidden(bool(text) and text not in (row.text(0) + ' ' + row.text(1)).lower())

    def _double(self, row, col):
        self.urls = [row.data(0, Qt.UserRole)]
        super().accept()

    def _update(self):
        n = len(self._checked())
        self.ok_btn.setEnabled(n > 0)
        self.ok_btn.setText(f'打开 {n} 个' if n > 1 else '打开')

    def _checked(self):
        return [self.tree.topLevelItem(i).data(0, Qt.UserRole) for i in range(self.tree.topLevelItemCount())
                if self.tree.topLevelItem(i).checkState(0) == Qt.Checked]

    def accept(self):
        self.urls = self._checked()
        if self.urls:
            super().accept()


# ---------------------------------------------------------------- 主窗口里的 Telegram 逻辑

class TgMixin:
    """MainWindow 里和 Telegram 有关的部分（引擎是 self.pan，和网盘共用）。"""

    def _tg_init(self):
        self.tg_cards = {}           # 链接的键 → TgCard
        self.tg_status = {}
        self.pan.tg_scan_progress.connect(self._tg_on_scan_progress)
        self.pan.ready.connect(lambda _d: self._tg_on_ready())
        self.pan.before_net = self.tg_apply_proxy
        self.pan.tasks_changed.connect(lambda *_: self._tg_refresh_marks())

    def _tg_on_ready(self):
        self.tg_apply_proxy(force=True)
        self.tg_refresh_status()

    def tg_apply_proxy(self, force=False):
        """连接 Telegram、Mega、PikPak 用的代理：设置里填的代理，没填就用 Windows 的系统代理（国内直连不了它们）。"""
        proxy = (self.settings.proxy or '').strip() or system_proxy()
        if force or proxy != getattr(self, '_tg_proxy', None):
            self._tg_proxy = proxy
            self.pan.call('tgConfig', {'proxy': proxy})

    def tg_refresh_status(self, after=None):
        def done(res, err):
            if res:
                self.tg_status = res
            if self.settings_panel is not None and hasattr(self.settings_panel, 'refresh_tg_account'):
                self.settings_panel.refresh_tg_account()
            if after:
                after(self.tg_status)
        self.pan.call('tgStatus', None, done)

    def tg_save_dir(self, title):
        """保存到「下载目录\\Telegram\\频道名」（频道里文件多，按频道分开放）。"""
        d = os.path.join(self.settings.download_dir, NAME)
        if title:
            d = os.path.join(d, safe_dir_name(title))
        return d

    def tg_detect(self, text, done):
        """引擎暂时不可用时先保留原链接，卡片仍能重试。"""
        if not has_tg_link(text):
            done([])
            return

        def receive(result, error):
            if not error and isinstance(result, list):
                done(result)
                return
            if error:
                log.warning('识别 Telegram 链接失败: %s', error)
            from . import core
            links = [{'url': u} for u in core.extract_urls(text) if is_tg_url(u)]
            if SAVED_URL in text:
                links.append({'url': SAVED_URL})
            done(links)

        if self.pan.alive:
            self.pan.call('tgDetect', {'text': text}, receive)
        else:
            receive(None, '')

    def _tg_submit_links(self, links):
        n = 0
        for link in links:
            key = link_key(link)
            old = self.tg_cards.get(key)
            if old is not None and shiboken6.isValid(old):
                if old.state in ('error', 'login'):
                    old.open()
                self._pan_last_hit = old
                continue
            card = TgCard(self, link)
            self.tg_cards[key] = card
            self.res_list.insertWidget(n, card)
            card.open()
            n += 1
        if n:
            self._update_res_label()
        return n

    def tg_remove_card(self, card):
        card.close_share()
        self.tg_cards.pop(card.key, None)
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

    def _tg_clear_cards(self):
        for card in list(self.tg_cards.values()):
            if shiboken6.isValid(card):
                self.tg_remove_card(card)
        self.tg_cards.clear()

    def _tg_on_scan_progress(self, d):
        for card in self.tg_cards.values():
            if shiboken6.isValid(card):
                card.on_scan_progress(d)

    def _tg_refresh_marks(self):
        """有文件下载完：频道卡片里对应的行改成「已下载」。"""
        if not any(t.get('provider') == PROVIDER and t.get('status') == 'completed' for t in self.pan.tasks.values()):
            return
        for card in self.tg_cards.values():
            if shiboken6.isValid(card) and card.queued:
                card.on_tasks_done()

    def tg_record_parse(self, card):
        res = card.res or {}
        counts = res.get('counts') or {}
        info = ' · '.join(f'{KIND_NAMES[k]} {counts[k]}' for k in KINDS if counts.get(k))
        url = res.get('url') or card.link.get('url', '')
        if card.link.get('post'):
            url = card.link.get('url', url)
        pkey = f'tg:{res.get("peerId")}' + (f'/{card.link["post"]}' if card.link.get('post') else '')
        self._record_parse(PAN, pkey, res.get('title') or url, NAME, '', url, info, sum(counts.values()), 0)

    def tg_login(self, after=None):
        if not self.pan.alive:
            self.notify(self.pan.error or '解析组件没有运行', 'error')
            return False

        def show(status):
            self.tg_apply_proxy()
            dlg = TgLoginDialog(self, self.pan, status)
            if dlg.exec():
                who = (dlg.user or {}).get('name') or ''
                self.notify('已登录 Telegram' + (f'：{who}' if who else ''), 'ok')
                self.tg_refresh_status()
                for card in self.tg_cards.values():
                    if shiboken6.isValid(card) and card.state == 'login' and card is not getattr(after, '__self__', None):
                        card.open()
                if after:
                    after()
            else:
                self.tg_refresh_status()
        self.tg_refresh_status(show)
        return True

    def tg_logout(self):
        user = (self.tg_status.get('user') or {}).get('name') or ''
        if not ui.confirm(self, '退出 Telegram 登录？' + (f'（{user}）' if user else ''),
                          '本机保存的登录信息会被删除，Telegram 的「设备」列表里也不会再有这台电脑。'
                          '正在下载的 Telegram 文件会暂停，重新登录后可以继续。', ok='退出登录', danger=True):
            return

        def done(_r, err):
            if err:
                self.notify(f'退出登录出错：{err}', 'error')
            else:
                self.notify('已退出 Telegram 登录', 'ok')
            self.tg_refresh_status()
        self.pan.call('tgLogout', None, done)

    def tg_pick_channel(self):
        """「我的 Telegram 对话」：没登录先登录。"""
        if not self.pan.alive:
            self.notify(self.pan.error or '解析组件没有运行', 'error')
            return

        def go(status):
            if not status.get('loggedIn'):
                self.tg_login(self.tg_pick_channel)
                return
            dlg = TgPickerDialog(self, self.pan)
            if dlg.exec() and dlg.urls:
                links = [{'url': u, **self._tg_link_fields(u)} for u in dlg.urls]
                if self.fresh:
                    self._clear_results()
                    self.fresh = False
                n = self._tg_submit_links(links)
                self._go('parse')
                QTimer.singleShot(0, lambda: self.res_scroll.verticalScrollBar().setValue(0))
                if not n:
                    self.notify('已经在解析列表里了')
        self.tg_refresh_status(go)

    @staticmethod
    def _tg_link_fields(url):
        if url == SAVED_URL:
            return {'saved': True}
        m = re.match(r'https://t\.me/c/(\d+)', url)
        if m:
            return {'channel': int(m.group(1))}
        m = re.match(r'https://t\.me/([A-Za-z0-9_]+)', url)
        return {'username': m.group(1)} if m else {}
