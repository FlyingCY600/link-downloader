"""PySide6 Sniffer Studio page and MainWindow mixin for StreamFirefly integration."""
from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field

import shiboken6
from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .. import browser, core, page_sniff, ui
from ..titlebar import CAPTION_W, TITLE_H
from ..ui import Card, Chip, Combo, Dialog, HLine, Spark, sync_layout
from ..ui_kit import COLUMN, button, centered, clear_widget, label, scroll_area
from ..widgets import ElidedLabel
from .engine import ACTIVE_SOURCES, StreamSnifferEngine, _apply_verified, sniff_headless_once
from .manifest_server import ManifestServer
from .models import DetectionRule, DiscoveryConfig, ExtractionConfig, ExtractionRule, MediaCandidate
from .rules import (
    KINDS,
    canonicalize_url,
    detect_resource,
    extract_resource,
    load_config,
    save_config,
    validate_discovery,
    validate_extraction,
)
from .verifier import verify_candidates


def _fmt_duration(sec: float) -> str:
    whole = int(round(sec or 0))
    if whole <= 0:
        return ''
    h, rem = divmod(whole, 3600)
    m, s = divmod(rem, 60)
    return f'{h}:{m:02d}:{s:02d}' if h else f'{m:02d}:{s:02d}'


def _describe_candidate(cand: MediaCandidate) -> str:
    bits = []
    if cand.codec:
        bits.append(cand.codec)
    if cand.heights:
        top = cand.heights[0]
        bits.append(f'最高 {top}p' + (f'（{len(cand.heights)} 档）' if len(cand.heights) > 1 else ''))
    elif cand.width and cand.height:
        bits.append(f'{cand.width}×{cand.height}')
    if cand.live:
        bits.append('直播')
    elif cand.duration:
        bits.append(_fmt_duration(cand.duration))
    if cand.size:
        bits.append(core.fmt_size(cand.size))
    if cand.host:
        bits.append(cand.host)
    if cand.detection_reason:
        bits.append(cand.detection_reason)
    return '  ·  '.join(b for b in bits if b)


def _filter_match(cand: MediaCandidate, kind_filter: str, query: str, show_small: bool) -> bool:
    if not show_small and cand.small and not cand.pinned and not cand.focused:
        return False
    if kind_filter == 'video':
        if cand.kind not in ('video', 'hls', 'dash'):
            return False
    elif kind_filter == 'audio':
        if not cand.is_audio:
            return False
    elif kind_filter == 'image':
        if not cand.is_image:
            return False
    if query:
        q = query.lower()
        hay = ' '.join((
            cand.page_title or '',
            cand.url or '',
            cand.label or '',
            cand.mime or '',
            cand.host or '',
            cand.detection_reason or '',
        )).lower()
        if q not in hay:
            return False
    return True


def _sort_candidates(items: list[MediaCandidate], mode: str) -> list[MediaCandidate]:
    if mode == 'newest':
        return sorted(items, key=lambda c: (-int(c.pinned), -int(c.focused), -c.last_seen))
    if mode == 'size':
        return sorted(items, key=lambda c: (-int(c.pinned), -(c.size or 0), -(max(c.heights) if c.heights else 0)))
    if mode == 'duration':
        return sorted(items, key=lambda c: (-int(c.pinned), -(c.duration or 0), -c.last_seen))
    return sorted(
        items,
        key=lambda c: (
            -int(c.pinned),
            -int(c.focused),
            -int(c.source in ACTIVE_SOURCES),
            int(c.protected),
            int(c.small),
            -(max(c.heights) if c.heights else c.height or 0),
            -(c.duration or 0),
            -(c.size or 0),
            -c.last_seen,
        ),
    )


@dataclass
class _StudioState:
    engine: StreamSnifferEngine | None = None
    manifest_srv: ManifestServer | None = None
    selected: set[str] = field(default_factory=set)
    expanded: set[str] = field(default_factory=set)
    titles: dict[str, int] = field(default_factory=dict)
    selected_key: str = ''
    state: str = 'idle'
    error: str = ''
    type_filter: str = 'all'
    sort_mode: str = 'smart'
    show_small: bool = False
    search_text: str = ''
    discovery: DiscoveryConfig = field(default_factory=DiscoveryConfig)
    extraction: ExtractionConfig = field(default_factory=ExtractionConfig)
    prefs: dict = field(default_factory=dict)
    auto_cards: list = field(default_factory=list)
    auto_tokens: set[int] = field(default_factory=set)

    # UI widgets populated by _build_sniffer_page
    spark: object = None
    status: object = None
    url_edit: object = None
    start_btn: object = None
    stop_btn: object = None
    mode_combo: object = None
    auto_parse_chip: object = None
    deep_chip: object = None
    img_chip: object = None
    pause_chip: object = None
    pick_chip: object = None
    rescan_chip: object = None
    filter_chips: dict = field(default_factory=dict)
    search_edit: object = None
    sort_combo: object = None
    small_chip: object = None
    batch_bar: object = None
    select_all_btn: object = None
    batch_dl_btn: object = None
    batch_copy_btn: object = None
    key_card: object = None
    key_combo: object = None
    key_copy_btn: object = None
    empty_card: object = None
    list_layout: object = None
    scroll: object = None


class _AutoSniffCard(Card):
    """Lightweight temporary progress card shown in res_list while headless sniffing runs."""

    def __init__(self, url: str, on_stop):
        super().__init__(radius=16)
        self.url = url
        self.cancelled = False

        v = QVBoxLayout(self)
        v.setContentsMargins(16, 14, 16, 12)
        v.setSpacing(6)

        top = QHBoxLayout()
        top.setSpacing(10)
        self.spark = Spark(22)
        self.spark.set_busy(True)
        top.addWidget(self.spark)
        self.title_lbl = ElidedLabel(f'正在嗅探网页里的视频 · {url}', 'cardTitle')
        top.addWidget(self.title_lbl, 1)
        self.stop_btn = button('停止', lambda _=False: on_stop())
        top.addWidget(self.stop_btn)
        v.addLayout(top)

        self.sub_lbl = ElidedLabel(url, 'meta')
        v.addWidget(self.sub_lbl)
        self.tip_lbl = QLabel('正在后台分析播放地址并验证是否可下载（不会弹出浏览器窗口）…')
        self.tip_lbl.setObjectName('hint')
        self.tip_lbl.setWordWrap(True)
        v.addWidget(self.tip_lbl)


class _CandidateRowCard(Card):
    """Single discovered media candidate card inside the Sniffer Studio list."""

    def __init__(self, studio, cand: MediaCandidate, selected: bool, expanded: bool):
        super().__init__(radius=14)
        self.studio = studio
        self.cand = cand
        self.expanded = expanded

        v = QVBoxLayout(self)
        v.setContentsMargins(14, 12, 14, 12)
        v.setSpacing(6)

        top = QHBoxLayout()
        top.setSpacing(8)

        self.chk = QCheckBox()
        self.chk.setChecked(selected)
        self.chk.toggled.connect(lambda on: self.studio._ss_toggle_select(self.cand.id, on))
        top.addWidget(self.chk)

        self.type_tag = QLabel()
        self.type_tag.setObjectName('tagInfo')
        self.type_tag.setMinimumWidth(50)
        self.type_tag.setAlignment(Qt.AlignCenter)
        top.addWidget(self.type_tag)

        self.badge_labels: dict[str, QLabel] = {}
        for key, text, obj in (
            ('pinned', '已拾取', 'tagOk'),
            ('focused', '播放中', 'tagOk'),
            ('inline', '内联清单', 'tagAccent'),
            ('live', '直播', 'tagAccent'),
            ('aes', 'AES-128', 'tagInfo'),
            ('drm', 'DRM', 'metaError'),
        ):
            lab = QLabel(text)
            lab.setObjectName(obj)
            lab.hide()
            self.badge_labels[key] = lab
            top.addWidget(lab)

        self.title_lbl = ElidedLabel('', 'cardTitle')
        top.addWidget(self.title_lbl, 1)

        self.detail_btn = button('详情', lambda _=False: self.studio._ss_toggle_expand(self.cand.id), 'ghost')
        self.copy_btn = button('复制', lambda _=False: self.studio._ss_copy_candidate(self.cand), 'ghost')
        self.pick_btn = button(
            '选清晰度',
            lambda _=False: self.studio._ss_download_candidate(self.cand, auto=False),
            'ghost',
            '加入到解析结果列表，手动选择清晰度后再下载',
        )
        self.dl_btn = button(
            '下载',
            lambda _=False: self.studio._ss_download_candidate(self.cand, auto=True),
            'primary',
            '按最高画质自动解析并下载',
        )
        for b in (self.detail_btn, self.copy_btn, self.pick_btn, self.dl_btn):
            top.addWidget(b)
        v.addLayout(top)

        self.meta_lbl = ElidedLabel('', 'metaStrong')
        v.addWidget(self.meta_lbl)

        self.detail_box = clear_widget()
        dv = QVBoxLayout(self.detail_box)
        dv.setContentsMargins(0, 4, 0, 0)
        dv.setSpacing(4)
        dv.addWidget(HLine())
        self.url_lbl = QLabel()
        self.url_lbl.setObjectName('meta')
        self.url_lbl.setWordWrap(True)
        self.url_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        dv.addWidget(self.url_lbl)
        self.extra_lbl = QLabel()
        self.extra_lbl.setObjectName('rowDesc')
        self.extra_lbl.setWordWrap(True)
        self.extra_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        dv.addWidget(self.extra_lbl)
        self.manifest_preview = QPlainTextEdit()
        self.manifest_preview.setReadOnly(True)
        self.manifest_preview.setMaximumHeight(120)
        dv.addWidget(self.manifest_preview)
        v.addWidget(self.detail_box)

        self.bind(cand, selected, expanded)

    def bind(self, cand: MediaCandidate, selected: bool, expanded: bool) -> None:
        self.cand = cand
        self.expanded = expanded
        if self.chk.isChecked() != selected:
            self.chk.blockSignals(True)
            self.chk.setChecked(selected)
            self.chk.blockSignals(False)

        self.type_tag.setText(cand.label or cand.kind.upper())
        self.badge_labels['pinned'].setVisible(cand.pinned)
        self.badge_labels['focused'].setVisible(cand.focused and not cand.pinned)
        self.badge_labels['inline'].setVisible(cand.inline_manifest is not None)
        self.badge_labels['live'].setVisible(cand.live)
        self.badge_labels['aes'].setVisible(cand.has_aes_key)
        self.badge_labels['drm'].setVisible(cand.protected)

        display_name = cand.page_title or cand.host or cand.url
        self.title_lbl.set_full_text(display_name, f'{display_name}\n{cand.url}')
        if cand.protected:
            self.meta_lbl.set_full_text('受版权保护（DRM），不支持绕过或下载  ·  ' + cand.host, cand.url)
        else:
            self.meta_lbl.set_full_text(_describe_candidate(cand), cand.url)

        can_dl = not cand.protected
        self.pick_btn.setVisible(can_dl and not cand.is_image)
        self.dl_btn.setVisible(can_dl)
        self.detail_btn.setText('收起' if expanded else '详情')
        self.detail_box.setVisible(expanded)
        if expanded:
            self.url_lbl.setText(f'地址：{cand.url}')
            extra_parts = [f'来源：{cand.source}']
            if cand.mime:
                extra_parts.append(f'MIME：{cand.mime}')
            if cand.referer:
                extra_parts.append(f'Referer：{cand.referer}')
            if cand.extraction:
                extra_parts.append(
                    f'提取源：{cand.extraction.get("originalUrl", "")}（已观测真实请求：'
                    f'{"是" if cand.extraction.get("observed") else "否"}）'
                )
            self.extra_lbl.setText('  |  '.join(extra_parts))
            if cand.inline_manifest is not None:
                self.manifest_preview.setPlainText(cand.inline_manifest.text[:4000])
                self.manifest_preview.setVisible(True)
            else:
                self.manifest_preview.setVisible(False)


class StreamSnifferMixin:
    """Mixin adding StreamFirefly-based Web Resource Sniffer Studio to MainWindow."""

    def _stream_sniffer_init(self) -> None:
        disc, ext, prefs = load_config(self.settings)
        self._ss = _StudioState(discovery=disc, extraction=ext, prefs=prefs)

    def _build_sniffer_page(self) -> QWidget:
        s = self._ss
        page = clear_widget('page')
        outer = QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        head = clear_widget()
        head.setFixedHeight(TITLE_H)
        hh = QHBoxLayout(head)
        hh.setContentsMargins(24, 0, CAPTION_W + 20, 0)
        hh.setSpacing(8)
        s.spark = Spark(20)
        hh.addWidget(s.spark)
        hh.addWidget(label('网页资源嗅探工作台', 'headTitle'))
        s.status = ElidedLabel('基于 StreamFirefly 探针 · 就绪', 'meta')
        hh.addWidget(s.status, 1)
        hh.addWidget(button('规则与提取设置', lambda _=False: self._ss_open_rules_dialog(), 'ghost',
                            '配置识别规则、URL 提取规则并测试匹配', 'settings'))
        hh.addWidget(button('清空列表', lambda _=False: self._ss_clear(), 'ghost', '清空当前发现的资源', 'trash'))
        outer.addWidget(head)

        col = clear_widget()
        cv = QVBoxLayout(col)
        cv.setContentsMargins(0, 10, 0, 18)
        cv.setSpacing(12)

        ctrl = Card(radius=16)
        cl = QVBoxLayout(ctrl)
        cl.setContentsMargins(16, 14, 16, 14)
        cl.setSpacing(10)

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        s.url_edit = QLineEdit()
        s.url_edit.setPlaceholderText('输入网页地址，例如 https://www.example.com/video/123')
        s.url_edit.returnPressed.connect(self._ss_start_or_navigate)
        row1.addWidget(s.url_edit, 1)
        s.start_btn = button('开始嗅探', lambda _=False: self._ss_start_or_navigate(), 'primary', icon='play')
        s.stop_btn = button('停止', lambda _=False: self._ss_stop(), 'ghost', icon='stop')
        s.stop_btn.setVisible(False)
        row1.addWidget(s.start_btn)
        row1.addWidget(s.stop_btn)
        cl.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        s.mode_combo = Combo()
        s.mode_combo.addItem('后台无界面（静默嗅探）', True)
        s.mode_combo.addItem('可视浏览器（支持登录 / 人机验证 / 元素拾取）', False)
        s.mode_combo.setCurrentIndex(0 if s.prefs.get('headless', True) else 1)
        s.mode_combo.currentIndexChanged.connect(self._ss_mode_changed)
        row2.addWidget(s.mode_combo)

        s.auto_parse_chip = Chip('自动生成解析卡片', 'download', checkable=True,
                                 tip='后台嗅探到视频后，自动转成和首页一样的清晰度下载卡片')
        s.auto_parse_chip.setChecked(bool(s.prefs.get('auto_parse', True)))
        s.auto_parse_chip.toggled.connect(self._ss_toggle_auto_parse)
        row2.addWidget(s.auto_parse_chip)

        s.deep_chip = Chip('深度搜索', 'search', checkable=True,
                           tip='拦截 JSON.parse、atob、TextDecoder、Array.join 与同源 Worker，捕捉动态生成清单与 AES-128 密钥')
        s.deep_chip.setChecked(bool(s.prefs.get('deep_search')))
        s.deep_chip.toggled.connect(self._ss_toggle_deep)
        row2.addWidget(s.deep_chip)

        s.img_chip = Chip('包含图片', 'image', checkable=True, tip='同时列出来自网页的图片资源')
        s.img_chip.setChecked(bool(s.discovery.detect_images))
        s.img_chip.toggled.connect(self._ss_toggle_images)
        row2.addWidget(s.img_chip)

        s.pause_chip = Chip('暂停嗅探', 'pause', checkable=True, tip='暂停接收新发现的媒体候选')
        s.pause_chip.toggled.connect(self._ss_toggle_pause)
        s.pause_chip.setEnabled(False)
        row2.addWidget(s.pause_chip)

        s.pick_chip = Chip('拾取元素', 'signal', checkable=True,
                           tip='在可视浏览器窗口中点击视频/音频/图片，精准锁定资源（按 Esc 取消）')
        s.pick_chip.clicked.connect(lambda _=False: self._ss_toggle_picker())
        s.pick_chip.setEnabled(False)
        row2.addWidget(s.pick_chip)

        s.rescan_chip = Chip('重新扫描', 'refresh', checkable=False, tip='重新扫描当前页面 DOM 与资源时序并触发播放')
        s.rescan_chip.clicked.connect(lambda _=False: self._ss_rescan())
        s.rescan_chip.setEnabled(False)
        row2.addWidget(s.rescan_chip)
        row2.addStretch(1)
        cl.addLayout(row2)
        cv.addWidget(ctrl)

        fbar = Card(radius=14)
        fl = QVBoxLayout(fbar)
        fl.setContentsMargins(14, 10, 14, 10)
        fl.setSpacing(8)

        frow = QHBoxLayout()
        frow.setSpacing(6)
        s.filter_chips = {}
        for key, text in (('all', '全部'), ('video', '视频 / 流'), ('audio', '音频'), ('image', '图片')):
            ch = Chip(text, checkable=True, height=28, font_px=12)
            ch.setChecked(key == 'all')
            ch.clicked.connect(lambda _=False, k=key: self._ss_set_type_filter(k))
            s.filter_chips[key] = ch
            frow.addWidget(ch)

        s.small_chip = Chip('显示小文件', checkable=True, height=28, font_px=12,
                            tip='显示小于 1.5 MB 的预览或广告片段')
        s.small_chip.toggled.connect(self._ss_toggle_small)
        frow.addWidget(s.small_chip)

        s.search_edit = QLineEdit()
        s.search_edit.setPlaceholderText('按名称 / 域名 / 类型筛选…')
        s.search_edit.textChanged.connect(self._ss_search_changed)
        frow.addWidget(s.search_edit, 1)

        s.sort_combo = Combo()
        s.sort_combo.addItem('智能推荐', 'smart')
        s.sort_combo.addItem('最新发现', 'newest')
        s.sort_combo.addItem('文件大小', 'size')
        s.sort_combo.addItem('时长', 'duration')
        s.sort_combo.currentIndexChanged.connect(self._ss_sort_changed)
        frow.addWidget(s.sort_combo)
        fl.addLayout(frow)

        s.batch_bar = clear_widget()
        bl = QHBoxLayout(s.batch_bar)
        bl.setContentsMargins(0, 2, 0, 0)
        bl.setSpacing(8)
        s.select_all_btn = button('全选当前', lambda _=False: self._ss_toggle_select_all(), 'ghost')
        s.batch_dl_btn = button('批量加入解析队列', lambda _=False: self._ss_batch_download(), 'primary', icon='download')
        s.batch_copy_btn = button('复制选中链接', lambda _=False: self._ss_batch_copy(), 'ghost', icon='copy')
        bl.addWidget(s.select_all_btn)
        bl.addWidget(s.batch_dl_btn)
        bl.addWidget(s.batch_copy_btn)
        bl.addStretch(1)
        s.batch_bar.hide()
        fl.addWidget(s.batch_bar)
        cv.addWidget(fbar)

        s.key_card = Card(radius=14)
        kl = QHBoxLayout(s.key_card)
        kl.setContentsMargins(14, 10, 14, 10)
        kl.setSpacing(8)
        kl.addWidget(label('深度搜索发现疑似 AES-128 密钥（仅内存保存）：', 'metaStrong'))
        s.key_combo = Combo()
        s.key_combo.currentIndexChanged.connect(self._ss_key_changed)
        kl.addWidget(s.key_combo, 1)
        s.key_copy_btn = button('复制密钥 Hex', lambda _=False: self._ss_copy_key(), 'ghost', icon='copy')
        kl.addWidget(s.key_copy_btn)
        s.key_card.hide()
        cv.addWidget(s.key_card)

        s.empty_card = Card(radius=16)
        el = QVBoxLayout(s.empty_card)
        el.setContentsMargins(20, 18, 20, 18)
        el.setSpacing(8)
        el.addWidget(label('如何使用网页资源嗅探工作台', 'cardTitle'))
        guide = label(
            '1. 在首页输入框直接粘贴任意网页链接，或在此处输入链接并使用默认「后台无界面 + 自动生成解析卡片」，'
            '嗅探到的视频会直接生成和普通视频一样的清晰度下载卡片。\n'
            '2. 需要登录、过人机验证，或页面播放器较特殊时，请切换为「可视浏览器」模式，还可用「拾取元素」直接在网页上点击视频。\n'
            '3. 「深度搜索」默认开启，可捕捉脚本动态拼装的内存 HLS/DASH 清单与疑似 AES-128 密钥。\n'
            '4. 若需要精细筛选多个资源或配置自定义识别 / URL 提取规则，可取消勾选「自动生成解析卡片」留在工作台查看全部候选。',
            'whyBody',
            wrap=True,
        )
        el.addWidget(guide)
        cv.addWidget(s.empty_card)

        s.list_layout = QVBoxLayout()
        s.list_layout.setSpacing(10)
        cv.addLayout(s.list_layout)
        cv.addStretch(1)

        lane = ui.SCROLL_LANE
        s.scroll = scroll_area(centered(col, COLUMN, (24 - lane, 0, 24 - lane, 0)), bar='fluent_center')
        outer.addWidget(s.scroll, 1)
        return page

    # ------------------------------------------------------------------ Actions
    def open_stream_sniffer(self, url: str = '') -> None:
        text = (url or (self.composer.text() if hasattr(self, 'composer') else '')).strip()
        if text:
            urls = core.extract_urls(text)
            self._ss.url_edit.setText(urls[0] if urls else text)
        self._go('sniffer')
        self._ss.url_edit.setFocus()

    def _ss_ensure_engine(self) -> StreamSnifferEngine:
        s = self._ss
        if s.engine is None:
            emit = self.bridge.ui_call.emit
            s.engine = StreamSnifferEngine(
                discovery_config=s.discovery,
                extraction_config=s.extraction,
                on_change=lambda: emit(self._ss_refresh),
                on_status=lambda st, msg='': emit(lambda a=st, m=msg: self._ss_on_engine_status(a, m)),
                on_pick=lambda pick: emit(lambda p=pick: self._ss_on_picked(p)),
            )
        return s.engine

    def _ss_start_or_navigate(self) -> None:
        s = self._ss
        raw = s.url_edit.text().strip()
        if not raw:
            self.notify('请先输入网页地址', 'error')
            return
        found = core.extract_urls(raw) or core.extract_urls('https://' + raw)
        if not found:
            self.notify('没有识别到有效网址', 'error')
            return
        url = found[0]
        s.url_edit.setText(url)
        if not browser.available():
            self.notify(browser.NOT_FOUND, 'error')
            return

        headless = bool(s.mode_combo.currentData())
        deep = s.deep_chip.isChecked()
        auto_parse = s.auto_parse_chip is not None and s.auto_parse_chip.isChecked()

        if headless and auto_parse:
            if self.fresh:
                self._clear_results()
                self.fresh = False
            self.stream_sniff_auto(url, at=0)
            self._go('parse')
            return

        eng = self._ss_ensure_engine()

        if eng.running and eng.headless == headless:
            s.state = 'running'
            s.error = ''
            self._ss_refresh()
            threading.Thread(target=lambda: self._ss_run_nav(eng, url), daemon=True, name='ss-nav').start()
            return

        if eng.running:
            eng.stop(close_browser=True)

        s.selected.clear()
        s.expanded.clear()
        s.selected_key = ''
        s.state = 'starting'
        s.error = ''
        self._ss_refresh()

        def worker():
            try:
                eng.start(url, headless=headless, deep_search=deep)
            except Exception as exc:  # noqa: BLE001
                msg = str(exc) or type(exc).__name__
                self.bridge.ui_call.emit(lambda m=msg: self._ss_on_engine_status('failed', m))

        threading.Thread(target=worker, daemon=True, name='ss-start').start()

    def _ss_run_nav(self, eng: StreamSnifferEngine, url: str) -> None:
        try:
            eng.navigate(url)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc) or type(exc).__name__
            self.bridge.ui_call.emit(lambda m=msg: self._ss_on_engine_status('failed', m))

    def _ss_stop(self) -> None:
        s = self._ss
        if s.engine is not None:
            threading.Thread(
                target=lambda: s.engine.stop(close_browser=True),
                daemon=True,
                name='ss-stop',
            ).start()
        s.state = 'stopped'
        self._ss_refresh()

    def _ss_clear(self) -> None:
        s = self._ss
        s.selected.clear()
        s.expanded.clear()
        s.selected_key = ''
        if s.engine is not None:
            s.engine.clear()
        self._ss_refresh()

    def _ss_on_engine_status(self, state: str, msg: str = '') -> None:
        if not shiboken6.isValid(self):
            return
        self._ss.state = state
        self._ss.error = msg
        self._ss_refresh()

    def _ss_on_picked(self, pick: dict) -> None:
        if not shiboken6.isValid(self):
            return
        n = len(pick.get('urls') or [])
        self.notify(f'已拾取页面元素（匹配 {n} 个地址），已在列表置顶标记')
        self._ss_refresh()

    def _ss_mode_changed(self, _idx: int) -> None:
        s = self._ss
        s.prefs['headless'] = bool(s.mode_combo.currentData())
        save_config(self.settings, prefs=s.prefs)
        self._save_settings()
        self._ss_refresh()

    def _ss_toggle_auto_parse(self, on: bool) -> None:
        s = self._ss
        s.prefs['auto_parse'] = bool(on)
        save_config(self.settings, prefs=s.prefs)
        self._save_settings()

    def _ss_toggle_deep(self, on: bool) -> None:
        s = self._ss
        s.prefs['deep_search'] = bool(on)
        save_config(self.settings, prefs=s.prefs)
        self._save_settings()
        if s.engine is not None and s.engine.running:
            threading.Thread(
                target=lambda: s.engine.set_deep_search(on),
                daemon=True,
                name='ss-deep',
            ).start()

    def _ss_toggle_images(self, on: bool) -> None:
        s = self._ss
        s.discovery.detect_images = bool(on)
        save_config(self.settings, discovery=s.discovery)
        self._save_settings()
        if s.engine is not None:
            s.engine.update_rules(s.discovery, s.extraction)

    def _ss_toggle_pause(self, on: bool) -> None:
        eng = self._ss.engine
        if eng is not None and eng.running:
            threading.Thread(
                target=lambda: eng.set_paused(on),
                daemon=True,
                name='ss-pause',
            ).start()

    def _ss_toggle_picker(self) -> None:
        s = self._ss
        eng = s.engine
        if eng is None or not eng.running or eng.headless:
            s.pick_chip.setChecked(False)
            return
        if eng.picking:
            threading.Thread(target=eng.stop_picker, daemon=True, name='ss-pick-stop').start()
        else:
            threading.Thread(target=eng.start_picker, daemon=True, name='ss-pick-start').start()

    def _ss_rescan(self) -> None:
        eng = self._ss.engine
        if eng is not None and eng.running:
            threading.Thread(target=eng.rescan, daemon=True, name='ss-rescan').start()

    def _ss_set_type_filter(self, key: str) -> None:
        s = self._ss
        s.type_filter = key
        for k, ch in s.filter_chips.items():
            ch.setChecked(k == key)
        self._ss_refresh()

    def _ss_toggle_small(self, on: bool) -> None:
        self._ss.show_small = bool(on)
        self._ss_refresh()

    def _ss_search_changed(self, text: str) -> None:
        self._ss.search_text = text.strip()
        self._ss_refresh()

    def _ss_sort_changed(self, _idx: int) -> None:
        self._ss.sort_mode = self._ss.sort_combo.currentData() or 'smart'
        self._ss_refresh()

    def _ss_key_changed(self, _idx: int) -> None:
        self._ss.selected_key = self._ss.key_combo.currentData() or ''

    def _ss_copy_key(self) -> None:
        if self._ss.selected_key:
            QGuiApplication.clipboard().setText(self._ss.selected_key)
            self.notify('已复制 AES-128 密钥（Hex）')

    def _ss_toggle_select(self, cid: str, on: bool) -> None:
        if on:
            self._ss.selected.add(cid)
        else:
            self._ss.selected.discard(cid)
        self._ss_update_batch_bar()

    def _ss_toggle_expand(self, cid: str) -> None:
        if cid in self._ss.expanded:
            self._ss.expanded.remove(cid)
        else:
            self._ss.expanded.add(cid)
        self._ss_refresh()

    def _ss_visible_candidates(self) -> list[MediaCandidate]:
        s = self._ss
        if s.engine is None:
            return []
        all_items, _keys, _title = s.engine.snapshot()
        filtered = [c for c in all_items if _filter_match(c, s.type_filter, s.search_text, s.show_small)]
        return _sort_candidates(filtered, s.sort_mode)

    def _ss_toggle_select_all(self) -> None:
        s = self._ss
        vis = [c.id for c in self._ss_visible_candidates() if not c.protected]
        if vis and all(cid in s.selected for cid in vis):
            s.selected.difference_update(vis)
        else:
            s.selected.update(vis)
        self._ss_refresh()

    def _ss_update_batch_bar(self) -> None:
        s = self._ss
        vis = [c for c in self._ss_visible_candidates() if not c.protected]
        s.batch_bar.setVisible(bool(vis))
        picked = [c for c in vis if c.id in s.selected]
        s.select_all_btn.setText('取消全选' if vis and len(picked) == len(vis) else '全选当前')
        s.batch_dl_btn.setEnabled(bool(picked))
        s.batch_copy_btn.setEnabled(bool(picked))
        s.batch_dl_btn.setText(f'批量加入解析（{len(picked)}）' if picked else '批量加入解析队列')

    def _ss_copy_candidate(self, cand: MediaCandidate) -> None:
        QGuiApplication.clipboard().setText(cand.url)
        self.notify('已复制资源链接')

    def _ss_batch_copy(self) -> None:
        s = self._ss
        picked = [c.url for c in self._ss_visible_candidates() if c.id in s.selected and not c.protected]
        if picked:
            QGuiApplication.clipboard().setText('\n'.join(picked))
            self.notify(f'已复制 {len(picked)} 条资源链接')

    def _ss_batch_download(self) -> None:
        s = self._ss
        picked = [c for c in self._ss_visible_candidates() if c.id in s.selected and not c.protected]
        if not picked:
            return
        for cand in picked:
            self._ss_download_candidate(cand, auto=False, switch_page=False)
        self.notify(f'已将 {len(picked)} 个资源加入「解析结果」列表')
        self._go('parse')

    def _ss_enqueue_to_parse(
        self,
        cand: MediaCandidate,
        *,
        cookies=None,
        manifest_texts: dict[str, str] | None = None,
        aes_hex: str = '',
        auto: bool = False,
        at: int = 0,
        track_auto: bool = False,
    ) -> int | None:
        if cand.protected:
            return None
        s = self._ss
        target_url = cand.url
        texts_map = manifest_texts if manifest_texts is not None else (s.engine.manifest_texts if s.engine else {})

        if cand.inline_manifest is not None or (cand.kind == 'hls' and aes_hex):
            manifest_text = ''
            base_url = cand.url
            fmt = 'dash' if cand.kind == 'dash' else 'hls'
            if cand.inline_manifest is not None:
                manifest_text = cand.inline_manifest.text
                base_url = cand.inline_manifest.base_url or cand.url
                fmt = cand.inline_manifest.format
            elif cand.id in texts_map:
                manifest_text = texts_map[cand.id]

            if manifest_text:
                if s.manifest_srv is None:
                    s.manifest_srv = ManifestServer()
                try:
                    target_url = s.manifest_srv.register_manifest(
                        manifest_text, fmt, base_url=base_url, aes_key_hex=aes_hex
                    )
                except ValueError as exc:
                    self.notify(f'生成本地清单失败：{exc}', 'error')
                    return None

        old = next((r for r in self.rows.values() if r.url == target_url and r.state != 'error'), None)
        if old is not None:
            if old.card is not None and shiboken6.isValid(old.card):
                self.res_scroll.ensureWidgetVisible(old.card, 0, 40)
            return None

        from ..site_login import _to_cookie
        cookie_objs = [c if not isinstance(c, dict) else _to_cookie(c) for c in (cookies or ())]

        base_title = cand.page_title or cand.host or '网页媒体'
        used = s.titles.get(base_title, 0)
        s.titles[base_title] = used + 1
        title = base_title if not used else f'{base_title} ({used + 1})'

        token = self._new_row(target_url, at=max(0, at))
        if track_auto:
            s.auto_tokens.add(token)
        row = self.rows[token]
        row.extra = {
            'headers': dict(cand.headers),
            'cookies': cookie_objs,
            'title': title,
            'page': cand.page_url,
            'id': cand.stable_id(),
            'codec': cand.codec,
            'height': cand.heights[0] if len(cand.heights) == 1 else (cand.height or 0),
        }
        row.auto_download = auto
        self._start_parse(token)
        return token

    def _ss_download_candidate(self, cand: MediaCandidate, *, auto: bool = True, switch_page: bool = True) -> None:
        if cand.protected:
            self.notify('这个资源受 DRM 版权保护，无法下载', 'error')
            return

        s = self._ss
        eng = s.engine
        aes_hex = s.selected_key if (cand.kind == 'hls' and s.selected_key) else ''
        cookies = eng.cookies_for(cand.url) if (eng is not None and cand.url.startswith('http')) else []
        token = self._ss_enqueue_to_parse(cand, cookies=cookies, aes_hex=aes_hex, auto=auto, at=0)
        if token is None:
            self.notify('这个视频已经在解析结果里了')
            return
        if switch_page:
            self._go('parse')
            self.notify('已加入解析，解析完自动下载' if auto else '已加入解析结果，选好清晰度后点「下载」')

    def _ss_open_visible_studio(self, url: str) -> None:
        s = self._ss
        if s.mode_combo is not None:
            idx = s.mode_combo.findData(False)
            if idx >= 0:
                s.mode_combo.setCurrentIndex(idx)
        self.open_stream_sniffer(url)
        self._ss_start_or_navigate()

    def _ss_remove_auto_card(self, card) -> None:
        s = self._ss
        if card in s.auto_cards:
            s.auto_cards.remove(card)
        if shiboken6.isValid(card):
            card.cancelled = True
            card.spark.set_busy(False)
            self.res_list.removeWidget(card)
            card.hide()
            card.setParent(None)
            card.deleteLater()
        self._update_res_label()

    def _ss_clear_auto_cards(self) -> None:
        for card in list(self._ss.auto_cards):
            self._ss_remove_auto_card(card)
        self._ss.auto_tokens.clear()

    def _ss_handle_auto_parse_failed(self, token: int) -> bool:
        """Silently remove auto-sniffed ResultCards that fail metadata parsing."""
        s = self._ss
        if token not in s.auto_tokens:
            return False
        s.auto_tokens.discard(token)
        row = self.rows.get(token)
        if row is not None:
            self._append_log('info', f'网页嗅探候选无法读取清晰度，已自动隐藏：{row.url}')
        self._remove_result(token)
        if not s.auto_tokens and not s.auto_cards and not self.rows:
            self.notify('未从该网页找到可下载的视频')
        return True

    def stream_sniff_auto(self, url: str, at: int = 0) -> None:
        """Automatically sniff url headlessly, verify downloadability, and show only downloadable ResultCards."""
        s = self._ss
        emit = self.bridge.ui_call.emit
        log = self.bridge.log.emit

        def on_stop():
            self._ss_remove_auto_card(card)
            self.notify('已停止网页视频嗅探')

        card = _AutoSniffCard(url, on_stop=on_stop)
        s.auto_cards.append(card)
        self.res_list.insertWidget(max(0, at), card)
        self._update_res_label()
        if at == 0:
            self.res_scroll.verticalScrollBar().setValue(0)

        static_cookies = self._sniff_cookies(url)
        deep = bool(s.prefs.get('deep_search', True))
        disc_cfg = s.discovery
        ext_cfg = s.extraction

        def res_to_cand(r, title: str) -> MediaCandidate:
            ckind = 'audio' if r.audio else ('video' if r.kind == 'file' else r.kind)
            canon = canonicalize_url(r.url)
            return MediaCandidate(
                id=canon,
                url=r.url,
                canonical_url=canon,
                kind=ckind,
                label=r.label,
                mime=r.mime,
                size=r.size,
                duration=r.duration,
                heights=list(r.heights),
                codec=r.codec,
                live=r.live,
                protected=r.protected,
                small=r.small,
                page_url=r.page_url or url,
                page_title=r.page_title or title,
                headers=dict(r.headers),
                source='static',
                detection_reason='网页源码直链',
            )

        def work():
            title, static_found = '', []
            static_err = ''
            try:
                title, static_found = page_sniff.sniff_static(
                    url, cookies=static_cookies, log=log, stopped=lambda: card.cancelled
                )
            except page_sniff.SniffError as exc:
                static_err = str(exc)

            combined: dict[str, MediaCandidate] = {}
            cookies_map: dict[str, list] = {}
            manifest_texts: dict[str, str] = {}
            aes_keys = []
            drm = any(r.protected for r in static_found)

            static_cands: list[MediaCandidate] = []
            for r in static_found:
                c = res_to_cand(r, title)
                if static_cookies:
                    cookies_map[c.id] = list(static_cookies)
                if not c.small and not c.protected and not c.is_image:
                    static_cands.append(c)

            if static_cands and not card.cancelled:
                for res in verify_candidates(
                    static_cands,
                    cookies_by_id=cookies_map,
                    timeout=6.0,
                    stopped=lambda: card.cancelled,
                ):
                    if res.ok:
                        _apply_verified(res.candidate, res, manifest_texts)
                        combined[res.candidate.canonical_url] = res.candidate

            has_static_main = any(not c.is_audio and not c.is_image for c in combined.values())
            if not has_static_main and not card.cancelled and browser.available():
                try:
                    dyn_title, dyn_cands, dyn_cookies, dyn_texts, dyn_keys, dyn_drm = sniff_headless_once(
                        url,
                        discovery_config=disc_cfg,
                        extraction_config=ext_cfg,
                        deep_search=deep,
                        verified_only=True,
                        stopped=lambda: card.cancelled,
                    )
                    title = dyn_title or title
                    drm = drm or dyn_drm
                    manifest_texts.update(dyn_texts)
                    aes_keys = dyn_keys
                    for c in dyn_cands:
                        if not c.page_title and title:
                            c.page_title = title
                        prev = combined.get(c.canonical_url)
                        if prev is not None:
                            prev.merge_from(c)
                            if c.source in ACTIVE_SOURCES and prev.source not in ACTIVE_SOURCES:
                                prev.source = c.source
                        else:
                            combined[c.canonical_url] = c
                        if c.id in dyn_cookies:
                            cookies_map[c.id] = dyn_cookies[c.id]
                except Exception as exc:  # noqa: BLE001
                    if not static_err:
                        static_err = str(exc) or type(exc).__name__

            if card.cancelled:
                return

            all_cands = list(combined.values())
            main_cands = [c for c in all_cands if not c.small and not c.protected and not c.is_image and not c.is_audio]
            if not main_cands:
                main_cands = [c for c in all_cands if not c.small and not c.protected and c.is_audio]
            picks = _sort_candidates(main_cands, 'smart')[:3]

            def finish():
                if not shiboken6.isValid(self) or not shiboken6.isValid(card) or card.cancelled:
                    return
                pos = max(0, self.res_list.indexOf(card))
                if picks:
                    aes_hex = aes_keys[0].hex if aes_keys else ''
                    added = 0
                    for cand in picks:
                        key_for_cand = aes_hex if (cand.kind == 'hls' and cand.has_aes_key and aes_hex) else ''
                        tok = self._ss_enqueue_to_parse(
                            cand,
                            cookies=cookies_map.get(cand.id),
                            manifest_texts=manifest_texts,
                            aes_hex=key_for_cand,
                            auto=False,
                            at=pos + added,
                            track_auto=True,
                        )
                        if tok is not None:
                            added += 1
                    self._ss_remove_auto_card(card)
                    if added:
                        self.notify(f'已从网页嗅探到 {added} 个可下载视频，正在读取清晰度…')
                    return

                self._ss_remove_auto_card(card)
                if drm or any(c.protected for c in all_cands):
                    self.notify('这个页面的视频受 DRM 版权保护，无法下载', 'error')
                elif not browser.available() and not static_found:
                    self.notify(static_err or browser.NOT_FOUND, 'error')
                else:
                    self.notify('未从该网页找到可下载的视频')

            emit(finish)

        threading.Thread(target=work, daemon=True, name='ss-auto').start()

    def _ss_refresh(self) -> None:
        s = self._ss
        if not shiboken6.isValid(self) or s.list_layout is None:
            return
        eng = s.engine
        running = bool(eng and eng.running)
        busy = s.state in ('starting', 'running') and (running or s.state == 'starting')
        s.spark.set_busy(busy)
        s.stop_btn.setVisible(running or s.state == 'starting')
        s.start_btn.setText('跳转到新网址' if running else '开始嗅探')
        s.pause_chip.setEnabled(running)
        s.rescan_chip.setEnabled(running)
        s.pick_chip.setEnabled(running and bool(eng and not eng.headless))
        s.pick_chip.setChecked(bool(eng and eng.picking))
        if eng is not None and s.pause_chip.isChecked() != eng.paused:
            s.pause_chip.blockSignals(True)
            s.pause_chip.setChecked(eng.paused)
            s.pause_chip.blockSignals(False)

        if eng is not None:
            all_items, keys, title = eng.snapshot()
            total = len(all_items)
        else:
            total, keys, title = 0, [], ''

        if s.state == 'failed' and s.error:
            status_text = f'出错：{s.error}'
        elif s.state == 'starting':
            status_text = '正在打开浏览器并注入 StreamFirefly 探针…'
        elif running:
            mode_tag = '后台无界面' if (eng and eng.headless) else '可视浏览器'
            deep_tag = ' · 深度搜索已开' if (eng and eng.deep_search) else ''
            pause_tag = ' · 已暂停' if (eng and eng.paused) else ''
            status_text = f'{mode_tag}{deep_tag}{pause_tag} · 已发现 {total} 个资源' + (f' · {title}' if title else '')
        elif s.state == 'closed':
            status_text = f'浏览器窗口已关闭 · 共保留 {total} 个资源'
        elif s.state == 'stopped':
            status_text = f'已停止 · 共发现 {total} 个资源'
        else:
            status_text = '基于 StreamFirefly 探针 · 就绪'
        s.status.set_full_text(status_text, status_text)

        if keys:
            s.key_card.show()
            cur_data = s.selected_key
            s.key_combo.blockSignals(True)
            s.key_combo.clear()
            s.key_combo.addItem('不使用内存密钥（默认）', '')
            for k in keys:
                s.key_combo.addItem(f'{k.hex[:16]}… ({k.source})', k.hex)
            idx = max(0, s.key_combo.findData(cur_data))
            s.key_combo.setCurrentIndex(idx)
            s.selected_key = s.key_combo.currentData() or ''
            s.key_combo.blockSignals(False)
        else:
            s.key_card.hide()
            s.selected_key = ''

        shown = self._ss_visible_candidates()
        s.empty_card.setVisible(not shown)
        desired = []
        for cand in shown:
            sel = cand.id in s.selected
            exp = cand.id in s.expanded
            sig = (
                cand.label,
                cand.url,
                cand.page_title,
                tuple(cand.heights),
                cand.codec,
                round(cand.duration or 0, 1),
                cand.size,
                cand.live,
                cand.protected,
                cand.has_aes_key,
                cand.pinned,
                cand.focused,
                cand.detection_reason,
                cand.inline_manifest is not None,
                sel,
                exp,
            )
            desired.append((
                cand.id,
                sig,
                lambda c=cand, se=sel, ex=exp: _CandidateRowCard(self, c, se, ex),
                lambda w, c=cand, se=sel, ex=exp: w.bind(c, se, ex),
            ))
        sync_layout(s.list_layout, desired)
        self._ss_update_batch_bar()

    # ------------------------------------------------------------------ Rules & Extraction Dialog
    def _ss_open_rules_dialog(self) -> None:
        s = self._ss
        disc = DiscoveryConfig.from_dict(s.discovery.to_dict())
        ext = ExtractionConfig.from_dict(s.extraction.to_dict())

        dlg = Dialog(
            self.central,
            '嗅探识别规则与 URL 提取',
            '自定义规则会在内置媒体识别前执行（排除规则优先于识别规则）。所有规则保存在本地设置中。',
            width=720,
        )
        tabs = QTabWidget()

        t_disc = clear_widget()
        dl = QVBoxLayout(t_disc)
        dl.setContentsMargins(8, 10, 8, 8)
        dl.setSpacing(8)

        site_row = QHBoxLayout()
        site_mode_cb = Combo()
        site_mode_cb.addItem('排除以下站点', 'exclude')
        site_mode_cb.addItem('仅嗅探以下站点', 'include')
        site_mode_cb.setCurrentIndex(1 if disc.site_mode == 'include' else 0)
        sites_edit = QLineEdit(', '.join(disc.sites))
        sites_edit.setPlaceholderText('站点域名列表，逗号分隔，例如 example.com, *.cdn.net')
        site_row.addWidget(site_mode_cb)
        site_row.addWidget(sites_edit, 1)
        dl.addLayout(site_row)

        disc_list_box = QVBoxLayout()
        disc_list_box.setSpacing(6)
        disc_wrap = clear_widget()
        disc_wrap.setLayout(disc_list_box)
        disc_scroll = scroll_area(disc_wrap)
        disc_scroll.setFixedHeight(170)
        dl.addWidget(disc_scroll)

        def _make_rule_row(rule, target_list, refresh_fn):
            row = Card(radius=10)
            rh = QHBoxLayout(row)
            rh.setContentsMargins(10, 6, 10, 6)
            rh.setSpacing(8)
            chk = QCheckBox()
            chk.setChecked(rule.enabled)
            chk.toggled.connect(lambda on, r=rule: setattr(r, 'enabled', on))
            rh.addWidget(chk)
            act_text = '排除' if getattr(rule, 'action', 'include') == 'exclude' else '识别'
            field_text = getattr(rule, 'field', 'url')
            desc = f'[{act_text} · {rule.kind}] {rule.name}  —  {field_text}: {rule.pattern}'
            rh.addWidget(ElidedLabel(desc, 'metaStrong'), 1)
            rm = button('删除', lambda _=False, r=rule: (target_list.remove(r), refresh_fn()), 'ghost')
            rh.addWidget(rm)
            return row

        def refresh_disc_rows():
            sync_layout(disc_list_box, [
                (
                    r.id,
                    (r.name, r.enabled, r.action, r.field, r.pattern, r.kind),
                    lambda rule=r: _make_rule_row(rule, disc.rules, refresh_disc_rows),
                    None,
                )
                for r in disc.rules
            ])

        refresh_disc_rows()

        add_d = QHBoxLayout()
        add_d.setSpacing(6)
        d_name = QLineEdit()
        d_name.setPlaceholderText('规则名称')
        d_act = Combo()
        d_act.addItem('识别', 'include')
        d_act.addItem('排除', 'exclude')
        d_field = Combo()
        d_field.addItem('URL 正则', 'url')
        d_field.addItem('扩展名', 'extension')
        d_field.addItem('MIME', 'mime')
        d_pat = QLineEdit()
        d_pat.setPlaceholderText('匹配内容（如 .*\\.m3u8 或 mp4）')
        d_kind = Combo()
        for k in KINDS:
            d_kind.addItem(k, k)
        d_kind.setCurrentIndex(KINDS.index('video'))
        add_d_btn = button('添加规则', None, 'primary')
        for w in (d_name, d_act, d_field, d_pat, d_kind, add_d_btn):
            add_d.addWidget(w)
        dl.addLayout(add_d)

        def on_add_disc():
            pat = d_pat.text().strip()
            name = d_name.text().strip() or pat
            if not pat:
                return
            candidate = DetectionRule(
                id='r_' + uuid.uuid4().hex[:8],
                name=name[:80],
                enabled=True,
                action=d_act.currentData() or 'include',
                field=d_field.currentData() or 'url',
                pattern=pat,
                flags='i',
                kind=d_kind.currentData() or 'video',
            )
            test_cfg = DiscoveryConfig(
                version=1,
                rules=[*disc.rules, candidate],
                sites=[item.strip() for item in sites_edit.text().split(',') if item.strip()],
                site_mode=site_mode_cb.currentData() or 'exclude',
                detect_images=disc.detect_images,
            )
            try:
                validate_discovery(test_cfg)
            except ValueError as exc:
                self.notify(str(exc), 'error')
                return
            disc.rules.append(candidate)
            d_name.clear()
            d_pat.clear()
            refresh_disc_rows()

        add_d_btn.clicked.connect(lambda _=False: on_add_disc())
        tabs.addTab(t_disc, '识别与过滤规则')

        t_ext = clear_widget()
        el = QVBoxLayout(t_ext)
        el.setContentsMargins(8, 10, 8, 8)
        el.setSpacing(8)
        el.addWidget(label('从重定向/接口请求 URL 中提取真实媒体地址（使用 $0、$1… 引用正则捕获组）', 'rowDesc', wrap=True))

        ext_list_box = QVBoxLayout()
        ext_list_box.setSpacing(6)
        ext_wrap = clear_widget()
        ext_wrap.setLayout(ext_list_box)
        ext_scroll = scroll_area(ext_wrap)
        ext_scroll.setFixedHeight(150)
        el.addWidget(ext_scroll)

        def refresh_ext_rows():
            sync_layout(ext_list_box, [
                (
                    r.id,
                    (r.name, r.enabled, r.pattern, r.output, r.decode, r.kind),
                    lambda rule=r: _make_rule_row(rule, ext.rules, refresh_ext_rows),
                    None,
                )
                for r in ext.rules
            ])

        refresh_ext_rows()

        add_e = QHBoxLayout()
        add_e.setSpacing(6)
        e_name = QLineEdit()
        e_name.setPlaceholderText('规则名称')
        e_pat = QLineEdit()
        e_pat.setPlaceholderText('正则，如 [?&]url=([^&]+)')
        e_out = QLineEdit('$1')
        e_out.setPlaceholderText('输出模板，如 $1')
        e_dec = QCheckBox('URL解码')
        e_dec.setChecked(True)
        e_kind = Combo()
        for k in ('video', 'hls', 'dash', 'audio'):
            e_kind.addItem(k, k)
        add_e_btn = button('添加提取规则', None, 'primary')
        for w in (e_name, e_pat, e_out, e_dec, e_kind, add_e_btn):
            add_e.addWidget(w)
        el.addLayout(add_e)

        def on_add_ext():
            pat = e_pat.text().strip()
            out = e_out.text().strip()
            if not pat or not out:
                return
            candidate = ExtractionRule(
                id='x_' + uuid.uuid4().hex[:8],
                name=(e_name.text().strip() or pat)[:80],
                enabled=True,
                pattern=pat,
                flags='i',
                output=out,
                decode=e_dec.isChecked(),
                kind=e_kind.currentData() or 'video',
            )
            try:
                validate_extraction(ExtractionConfig(version=1, rules=[*ext.rules, candidate]))
            except ValueError as exc:
                self.notify(str(exc), 'error')
                return
            ext.rules.append(candidate)
            e_name.clear()
            e_pat.clear()
            refresh_ext_rows()

        add_e_btn.clicked.connect(lambda _=False: on_add_ext())
        tabs.addTab(t_ext, 'URL 提取规则')

        t_test = clear_widget()
        tl = QVBoxLayout(t_test)
        tl.setContentsMargins(8, 10, 8, 8)
        tl.setSpacing(8)
        test_url = QLineEdit()
        test_url.setPlaceholderText('输入待测试 URL，如 https://cdn.example.com/play?url=https%3A%2F%2Fa.com%2Fv.m3u8')
        test_mime = QLineEdit()
        test_mime.setPlaceholderText('可选 MIME，如 application/vnd.apple.mpegurl')
        test_out = QPlainTextEdit()
        test_out.setReadOnly(True)
        test_out.setFixedHeight(160)
        run_test_btn = button('测试规则匹配', None, 'primary')

        def on_test_rule():
            sample = {'url': test_url.text().strip(), 'mime': test_mime.text().strip(), 'page_url': test_url.text().strip()}
            if not sample['url']:
                return
            cur_disc = DiscoveryConfig(
                version=1,
                rules=list(disc.rules),
                sites=[item.strip() for item in sites_edit.text().split(',') if item.strip()],
                site_mode=site_mode_cb.currentData() or 'exclude',
                detect_images=disc.detect_images,
            )
            res = detect_resource(sample, cur_disc, explain=True)
            ext_res = extract_resource(sample, ext)
            lines = [f'识别结果：{res.kind or "未识别"}（{res.reason}）']
            for st in res.steps:
                lines.append(f'  - 识别规则 [{st.name}]: {st.reason}')
            lines.append(f'提取结果：{ext_res.url or "无"}')
            for st in ext_res.steps:
                lines.append(f'  - 提取规则 [{st.name}]: {st.reason}')
            test_out.setPlainText('\n'.join(lines))

        run_test_btn.clicked.connect(lambda _=False: on_test_rule())
        tl.addWidget(test_url)
        tl.addWidget(test_mime)
        tl.addWidget(run_test_btn, 0, Qt.AlignLeft)
        tl.addWidget(test_out)
        tabs.addTab(t_test, '规则调试')

        dlg.body.addWidget(tabs)
        dlg.add_button('取消')
        dlg.add_button('保存规则', 'ok', 'primary')
        if dlg.exec() != 'ok':
            return

        disc.site_mode = site_mode_cb.currentData() or 'exclude'
        disc.sites = [item.strip() for item in sites_edit.text().split(',') if item.strip()]
        try:
            s.discovery = validate_discovery(disc)
            s.extraction = validate_extraction(ext)
        except ValueError as exc:
            self.notify(f'保存失败：{exc}', 'error')
            return
        save_config(self.settings, discovery=s.discovery, extraction=s.extraction)
        self._save_settings()
        if s.engine is not None:
            s.engine.update_rules(s.discovery, s.extraction)
        self.notify('嗅探规则已保存')

    # ------------------------------------------------------------------ Shutdown
    def _stream_sniffer_shutdown(self) -> None:
        s = self._ss
        for c in list(s.auto_cards):
            c.cancelled = True
        if s.engine is not None:
            try:
                s.engine.stop(close_browser=True)
            except Exception:  # noqa: BLE001
                pass
        if s.manifest_srv is not None:
            try:
                s.manifest_srv.shutdown()
            except Exception:  # noqa: BLE001
                pass
