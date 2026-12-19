import datetime
import json
import logging
import os
import subprocess
import sys
import threading
import time
import traceback
import weakref
from concurrent.futures import ThreadPoolExecutor
from logging.handlers import RotatingFileHandler
import shiboken6
from PySide6.QtCore import (
    QByteArray, QEvent, QLibraryInfo, QObject, QPoint, QRectF, QSize, Qt, QTimer, QTranslator, QUrl, Signal,
)
from PySide6.QtGui import (
    QAction, QActionGroup, QDesktopServices, QFont, QFontMetrics, QGuiApplication, QIcon, QKeySequence,
    QPainter, QShortcut,
)
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMenu, QPlainTextEdit,
    QPushButton, QSizePolicy, QStackedWidget, QSystemTrayIcon, QVBoxLayout, QWidget,
)
from . import (
    collection, comments, explain, help_guide, APP_NAME, APP_VERSION, avatar, bilibili, browser, core,
    core_update, greetings, icons, pan, proc_job, runtime_update, logsafe, task_events, task_store, theme, ui,
)
from .bili_dialog import BiliLoginDialog
from .config import DATA, ROOT, Settings, ffmpeg_dir
from .episode_dialog import EpisodeDialog
from .folder_dialog import FolderDialog, TextDialog
from .cloud_ui import CloudMixin, task_cloud_text
from .pan_ui import PanMixin
from .search_panel import SearchPanel
from .history import PAN, VIDEO, History, video_key
from .hotkey import GlobalHotkey
from .section_dialog import SectionDialog
from .settings_dialog import SettingsPanel
from .theme import c
from .titlebar import CAPTION_W, TITLE_H, Frameless
from .sniff_ui import SniffMixin
from .tg_ui import TgMixin, is_tg_url
from .ui import (
    Card, Chip, Combo, Composer, HLine, IconButton, NavItem, PlatformTag, ProgressLine, SelectButton, Spark,
    sync_layout,
)
from .widgets import CoverDialog, CoverView, ElidedLabel, ShrinkLabel, ThumbLoader, cover_url, save_cover_bytes
from . import ui_kit
from .fmt import fmt_duration, fmt_speed, fmt_ago
from .ui_kit import (
    COLUMN, reveal_in_explorer, app_icon_path, set_btn_icon, _refresh_btn_icons, button, label,
    restyle, clear_widget, centered, scroll_area,
)
from .result_card import will_burn, danmaku_tag, danmaku_chip_tip, ResultRow, ResultCard
from .task_views import PROGRESS_STATE, TaskView, TaskHint
from .history_rows import HistoryRow, ParseRow
from .sidebar_widgets import _NavFilter, AccountButton, _SideGrip
from .update_mixin import UpdateMixin
from .bili_mixin import BiliMixin
from .history_page import HistoryPage
from .sidebar import SidebarMixin
from .results_page import ResultsPage, PRESETS, AUDIO_PRESETS, PRESET_BY_KEY
from .stream_sniffer.ui_studio import StreamSnifferMixin  # [stream-sniffer]


_themed_buttons = ui_kit._themed_buttons
log = logging.getLogger('app')

GITHUB_URL = 'https://github.com/MoyerZhang-Claude/link-downloader'
RETRY_PATH = os.path.join(DATA, 'retry_urls.json')     # 更新内核后重启：要自动重新解析的链接

greeting = greetings.greeting       # 首页问候语：按时间、星期、节日随机（见 greetings.py）


class Bridge(QObject):
    """后台线程 → 界面线程。"""
    parsed = Signal(int, object)
    parse_failed = Signal(int, object, str)      # (卡片, explain.Why, 原始报错)
    expanded = Signal(int, object)
    task_updated = Signal(object)
    log = Signal(str, str)
    collection_loaded = Signal(int, object, str)
    core_update = Signal(str, str)       # 有新内核（还没下载）：(新版本, 当前版本)
    core_ready = Signal(str)             # 新内核已经下载好，重启后生效
    core_latest = Signal()               # 查过了，内核已经是最新版本
    core_retry = Signal(str)             # 「更新内核后重试」下载完成（参数是错误信息，空 = 成功）
    parse_status = Signal(int, str)      # 解析前的准备工作（如下载 YouTube 组件）显示在卡片上
    ui_call = Signal(object)             # 后台线程干完活，把一个函数交回界面线程执行
    app_update = Signal(object)


def _page_fetch(url, marks):
    """解析时要用真的浏览器打开网页（抖音实况图）：用到了才加载这个模块"""
    from . import webpage
    return webpage.fetch(url, marks)


class MainWindow(CloudMixin, PanMixin, TgMixin, SniffMixin, StreamSnifferMixin, UpdateMixin, BiliMixin, HistoryPage, SidebarMixin, ResultsPage, QMainWindow):  # [stream-sniffer]
    def __init__(self, instance=None):
        super().__init__()
        # 在各页实际构建时才赋值。这里仅声明，不提前改变 hasattr 或 getattr 的结果。
        self.central: QWidget
        self.stack: QStackedWidget
        self.pages: dict
        self.side_grip: _SideGrip
        self.toast: ui.Toast
        self.notice: ui.NoticeBar
        self.frameless: Frameless
        self._nav_filter: _NavFilter
        self._shown_once: bool
        self._shutting_down: bool
        self._guard_exit: bool
        self._tour: QWidget
        self._gallery_picker: QWidget
        self.tray: QSystemTrayIcon | None
        self._tray_tip: str
        self.log_view: QPlainTextEdit

        # 侧边栏和账号
        self.sidebar: QFrame
        self.side_spark: Spark
        self.brand: ElidedLabel
        self.collapse_btn: IconButton
        self.side_top: QHBoxLayout
        self.nav_new: NavItem
        self.nav_search: NavItem
        self.nav_tasks: NavItem
        self.nav_hist: NavItem
        self.nav_sniffer: NavItem  # [stream-sniffer]
        self.navs: dict
        self.side_lists: QWidget
        self.recent_header: ui.SideHeader
        self.recent_box: QVBoxLayout
        self.expanded_sections: set
        self.side_scroll: ui.SmoothScrollArea
        self.update_hint: QWidget
        self.account: AccountButton
        self.sec_headers: dict
        self.sec_boxes: dict
        self._fav_loading: bool
        self._account_menu_closed: float

        # 解析、输入和剪贴板
        self.res_label: ElidedLabel
        self.parse_status: QLabel
        self.retry_btn: QPushButton
        self.parse_head: QWidget
        self.parse_stack: QStackedWidget
        self.hero_spark: Spark
        self.greeting: QLabel
        self.hero_slot: QVBoxLayout
        self.back_chip: Chip
        self.res_list: QVBoxLayout
        self.res_scroll: ui.SmoothScrollArea
        self.dock_slot: QVBoxLayout
        self.clip_bar: Card
        self.composer: Composer
        self.chip_cover: Chip
        self.chip_dm: Chip
        self.chip_sub: Chip
        self.chip_hdr: Chip
        self.folder_btn: SelectButton
        self.preset_btn: SelectButton
        self.composer_box: QWidget
        self.bili_chip: Chip
        self.clip_icon: QLabel
        self.clip_label: ElidedLabel
        self._clip_text: str
        self._greet_slot: str

        # 下载和历史
        self.tasks_status: ElidedLabel
        self.task_list: QVBoxLayout
        self.tasks_empty: QWidget
        self.hist_count: QLabel
        self.hist_clear_btn: QPushButton
        self.hist_view: ui.Segmented
        self.hist_search: QLineEdit
        self._search_action: QAction
        self._hist_timer: QTimer
        self.hist_filters: QHBoxLayout
        self.hist_list: QVBoxLayout
        self.hist_scroll: ui.SmoothScrollArea

        # 由网盘、Telegram、云盘和网页嗅探模块设置
        self.pan: pan.Engine
        self.pan_cards: dict
        self.pan_batches: dict
        self._pan_receipts: dict[str, int]
        self.pan_views: dict
        self.pan_lines: dict
        self._pan_captchas: set
        self._pan_captcha_open: bool
        self._pan_started: bool
        self._pan_last_hit: QWidget | None
        self.tg_cards: dict
        self.tg_status: dict
        self._tg_proxy: str
        self.cloud: object | None
        self.cloud_drive: object | None
        self.chip_cloud: Chip | None
        self._cloud_sig: QObject
        self._cloud_flags: dict
        self._cloud_attempted: set
        self._cloud_announced: set
        self._cloud_rec_views: dict
        self.sniff_cards: list
        self._sniff_titles: dict
        self._ss: object  # [stream-sniffer]

        self.instance = instance         # 「只能开一个」的锁：重启软件时要先放开
        self._core_new = ''              # 查到的新内核版本
        self._core_pending = False       # 新内核已经下载好，等重启
        self._core_latest = False        # 查过了，内核已经是最新的（这时报错像内核过期，也没有新内核可换）
        self._core_checked_on_failure = False
        self._core_updating = False
        self._restart_pending = False
        self._force_quit = False         # 退出时不再问「还有任务没下完」（安装新版本前已经问过了）
        self._app_rel = None             # 查到的软件新版本（app_update.parse_release 的结果）
        self.settings = Settings.load()
        ui.set_tips(self.settings.show_tips)
        browser.prefer(self.settings.login_browser)
        core.page_fetch = _page_fetch if self.settings.douyin_live else None
        self.bridge = Bridge()
        self.parser = core.Parser(lambda: self.settings, self.bridge.log.emit)
        self.manager = core.DownloadManager(lambda: self.settings, self.bridge.task_updated.emit,
                                            self.bridge.log.emit)
        self.thumbs = ThumbLoader(lambda: self.settings.proxy, self)
        self.thumbs.loaded.connect(self._on_thumb_loaded)
        from .gallery_ui import GalleryImages
        self.gallery_images = GalleryImages(lambda: self.settings.proxy, self)     # 图文帖的小图 / 大图
        self.rows = {}              # token -> ResultRow
        self._direct_request = 0    # 只接受最近一次复制直链的核验结果
        self._next_token = 1
        self.task_views = {}        # task.id -> TaskView（下载页）
        self.task_lines = {}        # task.id -> TaskView（解析结果卡片里）
        self.task_row = {}          # task.id -> 解析结果 token
        # 启动时剪贴板里已有的内容一律不理会，只提示之后新复制的链接
        self._last_clip = QGuiApplication.clipboard().text()
        self.setAcceptDrops(True)       # 把 .torrent 文件拖进窗口就打开
        self._clip_urls = []
        self._pending_cover_saves = {}   # url -> [(title, dir)]
        self.bili_account = None
        self._prev_status = {}           # task.id -> 上一次的状态（判断「刚完成」）
        self._batch_done = 0             # 本轮完成数，全部完成时提示
        self.hist_picking = False
        self.hist_submitting = False
        self.hist_rows = []
        self.hist_scope = None
        self.hist_pick = self.hist_send = None
        self._hist_limit = 150
        self._hist_gen = 0               # 历史页 / 侧边栏的数据在后台查：只用最后一次查询的结果
        self._side_gen = 0
        self._io = ThreadPoolExecutor(max_workers=1, thread_name_prefix='ui-io')    # 查数据库、看文件在不在
        self._stale_views = set()        # 页面不可见时跳过刷新的任务：切回来时补一次
        self._render_queue = []          # 等着画内容的解析卡片（一次加入很多链接时分批画）
        self._greet_checked = 0.0
        self._awake_at = 0.0            # 上次告诉系统「还在下载，先别睡眠」的时间
        self.page = 'parse'
        self.fresh = False               # 点了「解析新链接」：显示首页，之前的结果暂时收起
        self.settings_panel = None
        self.library_covers = None
        self.search_panel = None
        self.hist_section = None         # 历史记录页只看某个分区（None = 全部）
        self.hist_kind = None            # 历史记录页只看视频 / 网盘（None = 两类都看）
        self.hist_mode = 'parses'        # 历史记录页：parses 解析记录 / downloads 下载好的视频
        self._nav_hist, self._nav_pos = [], -1     # 去过的页面（鼠标侧键后退 / 前进）
        self.sections = {}
        try:
            self.history = History()
        except Exception as e:  # noqa: BLE001 - 历史库打不开时不影响下载
            self.history = None
            log.warning('打开下载历史失败: %s', e)

        self.bridge.parsed.connect(self._on_parsed)
        self.bridge.parse_failed.connect(self._on_parse_failed)
        self.bridge.expanded.connect(self._on_expanded)
        self.bridge.task_updated.connect(self._on_task_updated)
        self.bridge.log.connect(self._append_log)
        self.bridge.collection_loaded.connect(self._on_collection_loaded)
        self.bridge.core_update.connect(self._on_core_update)
        self.bridge.core_ready.connect(self._on_core_ready)
        self.bridge.core_latest.connect(self._on_core_latest)
        self.bridge.core_retry.connect(self._on_core_retry)
        self.bridge.parse_status.connect(self._on_parse_status)
        self.bridge.ui_call.connect(lambda fn: fn())
        runtime_update.log = self.bridge.log.emit
        self.bridge.app_update.connect(self._on_app_update)

        self.setWindowTitle(APP_NAME)          # 只显示在任务栏；窗口顶部没有系统标题栏（见 titlebar.py）
        self.setMinimumSize(980, 640)
        self._pan_init()
        self._tg_init()
        self._cloud_init()
        self._sniff_init()
        self._stream_sniffer_init()  # [stream-sniffer]
        self._parse_timer = QTimer(self, singleShot=True, interval=400)     # 一次解析很多链接时合并刷新
        self._parse_timer.timeout.connect(self._after_history_change)
        self._side_timer = QTimer(self, singleShot=True)                    # 侧边栏刷新：短时间内的多次合并成一次
        self._side_timer.timeout.connect(self._load_sidebar)
        self._render_timer = QTimer(self, singleShot=True)
        self._render_timer.timeout.connect(self._render_batch)
        self._res_label_timer = QTimer(self, singleShot=True)
        self._res_label_timer.timeout.connect(self._do_update_res_label)
        self._build_ui()
        theme.signals.changed.connect(self._on_theme_changed)
        if self.settings.window_geometry:
            self.restoreGeometry(QByteArray.fromBase64(self.settings.window_geometry.encode()))
        else:
            avail = QGuiApplication.primaryScreen().availableGeometry()
            self.resize(min(1280, int(avail.width() * 0.9)), min(860, int(avail.height() * 0.9)))
            self.move(avail.center() - self.rect().center())

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._refresh_status)
        self.timer.start(600)
        QGuiApplication.instance().applicationStateChanged.connect(self._on_app_state)
        self._really_quit = False
        self.hotkey = GlobalHotkey(QApplication.instance(), self)
        self.hotkey.activated.connect(self._hotkey_parse)
        self._apply_hotkey(silent=True)
        self._app_checked = self._core_checked = 0.0     # 上次检查软件 / 解析内核新版本的时间
        if self.settings.check_core_update:
            QTimer.singleShot(8000, self._check_core_update)
        if self.settings.check_app_update:
            QTimer.singleShot(5000, self._check_app_update)
        if not self.settings.tour_shown:          # 第一次打开：新手引导（只出现一次，可以跳过）
            from .help_ui import show_tour
            QTimer.singleShot(700, lambda: show_tour(self))
        self._bili_gen = 0                     # 登录 / 退出一次加一：之前发出去的检查，结果回来时作废
        self._bili_checking = False
        self._bili_checked_at = 0.0
        self._bili_fails = 0                   # 连着几次没连上 B站
        self._bili_retry = QTimer(self, singleShot=True)       # 没连上 B站：过一会儿自动再查（15 秒起，越来越久，最长 10 分钟）
        self._bili_retry.timeout.connect(self._check_bili)
        self._check_bili()
        self._bili_timer = QTimer(self)            # 软件一直开着时，每 4 小时检查一次是否需要续期
        self._bili_timer.setInterval(4 * 3600 * 1000)
        self._bili_timer.timeout.connect(lambda: bilibili.is_logged_in() and self._check_bili())
        self._bili_timer.start()
        # 电脑睡眠 / 休眠后醒来：系统会发 WM_POWERBROADCAST（见 titlebar.Frameless）；万一没收到，
        # 这个每分钟跑一次的定时器有没有「断档」也能看出来。醒来时网络往往还没连上，等一会儿再查（见 _on_system_resume）
        self._resumed_at = -1e9
        self._last_tick = time.time()
        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(60 * 1000)
        self._tick_timer.timeout.connect(self._minute_tick)
        self._tick_timer.start()
        self._setup_tray()
        self._tasks_save_timer = QTimer(self)
        self._tasks_save_timer.setSingleShot(True)
        self._tasks_save_timer.setInterval(1500)
        self._tasks_save_timer.timeout.connect(lambda: self._save_tasks(wait=False))
        QTimer.singleShot(0, self._restore_tasks)
        QTimer.singleShot(700, self._resume_retry)
        QTimer.singleShot(1500, self._secure_cookies)
        if not ffmpeg_dir():
            QTimer.singleShot(300, lambda: ui.alert(
                self, '没有找到 ffmpeg', '程序目录下的 ffmpeg 文件夹不见了：YouTube、B站 等需要合并音视频的高清格式将无法下载。\n'
                                       '重新安装软件可以恢复。'))

    # ------------------------------------------------------------ 界面
    def _build_ui(self):
        central = clear_widget('central')
        self.central = central
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self._build_sidebar())
        right = QVBoxLayout()
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(0)
        # 页面从窗口最顶上开始：最上面 TITLE_H 高的一行是标题栏（可以拖动窗口），右上角是最小化 / 最大化 / 关闭（titlebar.py）。
        # 解析结果页的「解析结果 · 全部下载」放在这一行、让开窗口按钮（像 Claude 的对话标题栏）；其他页的大标题在这一行下面
        self.stack = QStackedWidget()
        right.addWidget(self.stack, 1)
        root.addLayout(right, 1)
        self.pages = {'parse': self._build_parse_page(), 'tasks': self._build_tasks_page(),
                      'history': self._build_history_page(), 'log': self._build_log_page(),
                      'sniffer': self._build_sniffer_page()}  # [stream-sniffer]
        for w in self.pages.values():
            self.stack.addWidget(w)
        self.setCentralWidget(central)
        self.side_grip = _SideGrip(self, central)      # 侧边栏和主页的分界线：拖动改侧边栏宽度
        self.toast = ui.Toast(central)
        self.notice = ui.NoticeBar(central)
        self.frameless = Frameless(self)          # 去掉系统标题栏，右上角自己画窗口按钮
        self.frameless.on_resume = lambda: QTimer.singleShot(0, self._on_system_resume)
        QShortcut(QKeySequence('Ctrl+,'), self, activated=self._open_settings)
        QShortcut(QKeySequence('Alt+Left'), self, activated=lambda: self.nav_step(-1))
        QShortcut(QKeySequence('Alt+Right'), self, activated=lambda: self.nav_step(1))
        self._nav_filter = _NavFilter(self)
        QApplication.instance().installEventFilter(self._nav_filter)
        QShortcut(QKeySequence('Ctrl+L'), self, activated=self._new_parse)
        QShortcut(QKeySequence('Ctrl+K'), self, activated=self._open_search)
        # 焦点不在输入框里时按 Ctrl+V（输入框、搜索框里的粘贴它们自己处理）：粘贴链接并解析，截图就识别二维码
        QShortcut(QKeySequence.Paste, self, activated=self._paste_and_parse)
        self._set_collapsed(self.settings.sidebar_collapsed)
        self._update_parse_mode()
        self._refresh_sidebar()
        self._go('parse')

    def _bg(self, work, done=None, what=''):
        """work() 放到后台线程里跑（查数据库、看文件还在不在、写历史——这些碰到慢盘会卡住界面），
        跑完把结果交回界面线程：done(结果)。后台只有一条线程，先来的先做。"""
        def run():
            try:
                res = work()
            except Exception as e:  # noqa: BLE001
                log.warning('%s失败: %s', what or '后台任务', e)
                return
            if done is not None:
                self.bridge.ui_call.emit(lambda: done(res))
        self._io.submit(run)

    SIDE_W, SIDE_MIN, SIDE_MAX = 260, 200, 520

    def _go(self, page, _nav=False):
        if self.settings_panel is not None and self.settings_panel.isVisible():
            self.settings_panel.close_panel()
        if page != 'history' and self.hist_picking:
            self._pick_history(False)
        self.page = page
        self.stack.setCurrentWidget(self.pages[page])
        for key, n in self.navs.items():
            n.setChecked(key == page)
        if page == 'history':
            self._refresh_history()
        self._flush_stale()
        self._place_toast()
        if not _nav:
            self._nav_push()

    # ------------------------------------------------------------ 后退 / 前进（鼠标侧键、Alt+← / Alt+→）
    def _nav_state(self):
        """现在看的是哪一页（历史记录页还要记住看的是哪个分区、哪一类）"""
        hist = (self.hist_mode, self.hist_kind, self.hist_section) if self.page == 'history' else None
        return (self.page, self.fresh if self.page == 'parse' else None, hist)

    def _nav_push(self):
        st = self._nav_state()
        if self._nav_hist and self._nav_hist[self._nav_pos] == st:
            return
        del self._nav_hist[self._nav_pos + 1:]
        self._nav_hist.append(st)
        del self._nav_hist[:-50]
        self._nav_pos = len(self._nav_hist) - 1

    def nav_step(self, step):
        """step = -1 后退，+1 前进。设置面板开着时，后退先把它关掉。"""
        if step < 0 and self.settings_panel is not None and self.settings_panel.isVisible():
            self.settings_panel.close_panel()
            return
        pos = self._nav_pos + step
        if not 0 <= pos < len(self._nav_hist):
            return
        self._nav_pos = pos
        page, fresh, hist = self._nav_hist[pos]
        if page == 'parse' and fresh is not None and fresh != self.fresh:
            self.fresh = fresh
            self._update_parse_mode()
        if hist is not None:
            self.hist_mode, self.hist_kind, self.hist_section = hist
        self._go(page, _nav=True)

    @staticmethod
    def _clear_layout(lay):
        while lay.count():
            item = lay.takeAt(0)
            w = item.widget()
            if w:
                w.hide()           # 立刻从界面上拿掉（deleteLater 要等事件循环，期间会和新内容叠在一起）
                w.setParent(None)
                w.deleteLater()

    def _open_search(self):
        if self.search_panel is None:
            self.search_panel = SearchPanel(self.central, self)
        self.search_panel.open_search()

    def _place_toast(self):
        if not hasattr(self, 'toast'):
            return
        if self.page == 'parse' and self.parse_stack.currentIndex() == 1:
            self.toast.bottom = self.composer_box.height() + 24
        else:
            self.toast.bottom = 40
        if self.toast.isVisible():
            self.toast.place()
        self.notice.bottom = self.toast.bottom + 50
        self.notice.place()

    # 下载页 ----------------------------------------------------------
    def _page_header(self, title, right_widgets=(), sub=None):
        w = clear_widget()
        v = QVBoxLayout(w)
        # 大标题放在标题栏那一行（TITLE_H）下面再空 12px：窗口窄时右边的按钮正好在最小化 / 关闭下面，不能挨着
        v.setContentsMargins(0, TITLE_H + 12, 0, 12)
        v.setSpacing(6)
        h = QHBoxLayout()
        h.setSpacing(8)
        h.addWidget(label(title, 'pageTitle'))
        h.addStretch(1)
        for x in right_widgets:
            h.addWidget(x)
        v.addLayout(h)
        if sub is not None:
            v.addWidget(sub)
        return w

    def _build_tasks_page(self):
        page = clear_widget('page')
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        self.tasks_status = ElidedLabel('', 'meta')
        head = self._page_header('下载', [
            button('全部暂停', self._pause_all, icon='pause'), button('全部继续', self._resume_all, icon='play'),
            button('清除已结束', self._clear_finished, icon='trash')], self.tasks_status)
        v.addWidget(centered(head, COLUMN, (32, 0, 32, 0)))
        col = clear_widget()
        self.task_list = QVBoxLayout(col)
        self.task_list.setContentsMargins(0, 4, 0, 24)
        self.task_list.setSpacing(10)
        self.tasks_empty = self._empty_state('还没有下载任务', '在「解析新链接」里粘贴视频、网盘或 Telegram 链接')
        self.task_list.addWidget(self.tasks_empty)
        self.task_list.addStretch(1)
        lane = ui.SCROLL_LANE           # 和上面的标题左右对齐（见解析结果页的说明）
        v.addWidget(scroll_area(centered(col, COLUMN, (32 - lane, 0, 32 - lane, 0)), bar='fluent_center'), 1)
        return page

    def _empty_state(self, title, sub):
        w = clear_widget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 70, 0, 0)
        lay.setSpacing(10)
        sp = Spark(34, color_role='text4')
        lay.addWidget(sp, 0, Qt.AlignHCenter)
        t = label(title, 'serifSmall')
        t.setAlignment(Qt.AlignCenter)
        lay.addWidget(t)
        s = label(sub, 'hint')
        s.setAlignment(Qt.AlignCenter)
        lay.addWidget(s)
        ui.mark_tip(s)          # 引导新手的副标题：关掉「显示功能说明」后不显示
        return w

    # 日志页 ----------------------------------------------------------
    def _build_log_page(self):
        page = clear_widget('page')
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        self.log_view = QPlainTextEdit()
        self.log_view.setObjectName('log')
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(3000)
        head = self._page_header('日志', [
            button('复制全部', lambda: (QGuiApplication.clipboard().setText(logsafe.redact(self.log_view.toPlainText())),
                                        self.notify('日志已复制', 'ok')), icon='copy'),
            button('清空', self.log_view.clear, icon='trash')],
            ui.mark_tip(label('解析、下载的详细过程和报错。反馈问题时可以把这里的内容发过去'
                              f'（QQ 交流群 {help_guide.QQ_GROUP}，或 GitHub）。登录信息已经打码。', 'meta')))
        v.addWidget(centered(head, COLUMN, (32, 0, 32, 0)))
        card = Card(radius=14)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(10, 8, 6, 8)
        cl.addWidget(self.log_view)
        holder = clear_widget()
        hl = QVBoxLayout(holder)
        hl.setContentsMargins(0, 0, 0, 24)
        hl.addWidget(card)
        v.addWidget(centered(holder, COLUMN, (32, 0, 32, 0)), 1)
        return page

    # ------------------------------------------------------------ 外观
    def notify(self, text, kind='info'):
        self._place_toast()
        self.toast.show_message(text, kind)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._place_toast()
        if getattr(self, 'side_grip', None) is not None:
            self.side_grip.place()

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() == QEvent.WindowStateChange and not self.isMinimized():
            QTimer.singleShot(0, self._on_shown_again)

    def _on_shown_again(self):
        """从托盘 / 最小化回来：补上看不见时跳过的刷新，状态栏的定时器恢复正常频率。"""
        self._flush_stale()
        self._refresh_status()

    def showEvent(self, e):
        super().showEvent(e)
        if getattr(self, '_shown_once', False):
            QTimer.singleShot(0, self._on_shown_again)
        if not getattr(self, '_shown_once', False):
            self._shown_once = True
            ui.style_window(self, 'bg')
            self.frameless.apply()
            self.composer.edit.setFocus()
            # 窗口出来后再在后台加载解析内核，第一次解析时就已经准备好了
            QTimer.singleShot(30, lambda: threading.Thread(target=core.preload, daemon=True).start())

    def nativeEvent(self, event_type, message):
        r = self.frameless.native_event(event_type, message) if getattr(self, 'frameless', None) else None
        if r is not None:
            return True, r
        return super().nativeEvent(event_type, message)

    def apply_theme(self, mode):
        self.settings.theme = mode
        self._save_settings()
        theme.apply(QApplication.instance(), mode)

    def apply_oled(self, on):
        self._save_settings()
        # 等开关滑到位再换颜色：整个界面重画要零点几秒（电脑慢、卡片多时更久），马上换的话开关像是点了没反应
        QTimer.singleShot(160, lambda: theme.apply(QApplication.instance(), oled=self.settings.dark_oled))

    def _on_theme_changed(self):
        ui.style_window(self, 'bg')
        _refresh_btn_icons()
        self._search_action.setIcon(icons.icon('search', c('text3'), 18))
        self.clip_icon.setPixmap(icons.pixmap('clipboard', c('text3'), 16))
        for tv in list(self.task_views.values()) + list(self.task_lines.values()):
            if shiboken6.isValid(tv):
                tv.refresh(force=True)
        if self.page == 'history':
            self._refresh_history()
        for w in QApplication.allWidgets():
            w.update()

    # 把 .torrent 文件拖进窗口：直接打开；拖进图片：识别里面的二维码
    @staticmethod
    def _dropped_torrents(event):
        md = event.mimeData()
        if not md.hasUrls():
            return []
        return [u.toLocalFile() for u in md.urls()
                if u.isLocalFile() and u.toLocalFile().lower().endswith('.torrent')]

    @staticmethod
    def _dropped_images(event):
        from .qr_import import is_image_file
        md = event.mimeData()
        paths = [u.toLocalFile() for u in md.urls() if u.isLocalFile() and is_image_file(u.toLocalFile())] \
            if md.hasUrls() else []
        return paths or ([md.imageData()] if md.hasImage() and md.imageData() is not None else [])

    def dragEnterEvent(self, e):
        if self._dropped_torrents(e) or self._dropped_images(e):
            e.acceptProposedAction()
        else:
            super().dragEnterEvent(e)

    def dragMoveEvent(self, e):
        if self._dropped_torrents(e) or self._dropped_images(e):
            e.acceptProposedAction()
        else:
            super().dragMoveEvent(e)

    def dropEvent(self, e):
        paths = self._dropped_torrents(e)
        if not paths:
            imgs = self._dropped_images(e)
            if not imgs:
                super().dropEvent(e)
                return
            e.acceptProposedAction()
            if isinstance(imgs[0], str):
                self._qr_from_files(imgs)
            else:
                self._qr_from_images(imgs, '图片')
            return
        e.acceptProposedAction()
        self._go('parse')
        self._submit_torrent_files(paths)

    def _add_task_line(self, task, row):
        if row.card is None or not shiboken6.isValid(row.card):
            return
        line = TaskView(self, task, compact=True)
        row.card.tasks.addWidget(line)
        self.task_lines[task.id] = line

    def _on_task_updated(self, task):
        if task.id not in self.task_views:
            if task not in self.manager.tasks:
                return
            view = TaskView(self, task, compact=False)
            self.task_list.insertWidget(0, view)          # 新任务放最上面
            self.task_views[task.id] = view
            self.tasks_empty.hide()
            token = self.task_row.get(task.id)
            if token in self.rows and task.id not in self.task_lines:
                self._add_task_line(task, self.rows[token])
        task_events.advance(self._prev_status, task, self._on_status_changed)
        # 看不见的不刷新（下载页的卡片只在「下载」页可见，卡片里的进度条只在解析结果页可见）：切回来时补一次
        shown = self.isVisible() and not self.isMinimized()
        for views, page in ((self.task_views, 'tasks'), (self.task_lines, 'parse')):
            v = views.get(task.id)
            if v is not None:
                if not shiboken6.isValid(v):
                    views.pop(task.id, None)
                elif shown and self.page == page:
                    v.refresh()
                else:
                    self._stale_views.add((page, task.id))

    def _flush_stale(self):
        """把刚才因为看不见而跳过的刷新补上（切到这一页、窗口重新显示时调用）。"""
        if not self._stale_views or not self.isVisible() or self.isMinimized():
            return
        views = {'tasks': self.task_views, 'parse': self.task_lines}.get(self.page)
        if views is None:
            return
        for key in [k for k in self._stale_views if k[0] == self.page]:
            self._stale_views.discard(key)
            v = views.get(key[1])
            if v is not None and shiboken6.isValid(v):
                v.refresh()

    def _task_primary(self, task):
        s = task.status
        if s in (core.QUEUED, core.RUNNING):
            self.manager.pause(task)
        elif s in (core.PAUSED, core.FAILED, core.CANCELED):
            self.manager.resume(task)
        elif s in (core.DONE, core.EXISTS):
            self._open_file(task)

    def _task_secondary(self, task):
        if task.status in (core.DONE, core.EXISTS, core.CANCELED, core.FAILED):
            self._remove_task(task)
        elif task.live and task.recorded and not ui.confirm(
                self, f'录到的 {fmt_duration(task.recorded)} 不要了吗？', '会停止录制，并删掉已经录到的，没法恢复。\n'
                '想留下的话选「继续录」，再点方块按钮「结束录制」。', ok='删掉', cancel='继续录', danger=True):
            return
        else:
            self.manager.cancel(task)

    def _save_tasks(self, wait=True):
        """wait=False：只在界面线程里收集内容，写文件放到后台（任务状态变化时）；退出时用 wait=True 等它写完。"""
        try:
            (task_store.save if wait else task_store.save_async)(self.manager.tasks)
        except Exception as e:  # noqa: BLE001
            log.warning('保存未完成任务失败: %s', e)

    def _restore_tasks(self):
        tasks = task_store.load()
        for t in tasks:
            self.manager.restore(t)
        if tasks:
            self._save_tasks(wait=False)       # 旧版本留下的 tasks.json 里可能有明文 Cookie：马上按新格式重写
            failed = sum(t.status == core.FAILED for t in tasks)
            self.notify(f'已恢复 {len(tasks)} 个任务，其中 {failed} 个失败。到「下载」页单独重试失败的任务'
                        if failed else f'已恢复上次未完成的 {len(tasks)} 个任务（已暂停），在「下载」页点「全部继续」')

    def _cookies_imported(self, names):
        """cookies.txt 读进来、加密存好了：说清楚里面有哪些网站的登录信息。很多人是没登录就导出的，导入了也没有用"""
        from . import login_check, secure_store
        found = []
        for name in names:
            path = os.path.join(core.COOKIE_DIR, os.path.splitext(name)[0] + '.bin')
            found += [n for _key, n in login_check.sites_in(secure_store.load_cookies(path)) if n not in found]
        done = f'已把 {len(names)} 个 cookies 文件加密保存，明文文件已删除。'
        if found:
            self.notify(done + f'里面有 {"、".join(found)} 的登录信息', 'ok')
        else:
            self.notify(done + '里面没有常用网站的登录信息：是不是没登录就导出了？先登录那个网站，再导出一次', 'error')

    def _toggle_setting(self, name, value):
        setattr(self.settings, name, value)
        self._save_settings()
        if name == 'save_danmaku':
            self._sync_danmaku()

    def _sync_danmaku(self):
        """弹幕的设置改了：输入框下面开关的说明、解析卡片上的标签跟着变"""
        self.chip_dm.setToolTip(danmaku_chip_tip(self.settings))
        text, tip = danmaku_tag(self.settings)
        for row in self.rows.values():
            if row.dm_tag is not None and shiboken6.isValid(row.dm_tag):
                row.dm_tag.setText(text)
                row.dm_tag.setToolTip(tip)

    def _discard_failed(self, task):
        if ui.confirm(self, '清理这个失败任务？', '将删除本任务保留的文件，包括已下完但未处理好的原文件。只想移除记录，请取消后选「从列表移除」。',
                      ok='清理并移除', danger=True) and task.status == core.FAILED and task._settled.is_set():
            self.manager.cancel(task)
            self._remove_task(task)

    def _remove_task(self, task):
        if self.manager.remove(task):
            self._tasks_save_timer.start()
            for views in (self.task_views, self.task_lines):
                v = views.pop(task.id, None)
                if v is not None and shiboken6.isValid(v):
                    v.setParent(None)
                    v.deleteLater()
            self.task_row.pop(task.id, None)
            self.tasks_empty.setVisible(not (self.task_views or self.pan_views))

    def _open_file(self, task):
        # 有弹幕版时优先打开弹幕版（弹幕流畅，任何播放器都能看）
        path = task.burned_path if task.burned_path and os.path.exists(task.burned_path) else task.filepath
        if path and os.path.exists(path):
            os.startfile(path)
        else:
            self.notify('文件不存在（可能已被移动或删除）', 'error')

    def _pause_all(self):
        n = live = 0
        for t in list(self.manager.tasks):
            if t.status == core.RUNNING and t.live:         # 直播停了就接不上了：不跟着一起停
                live += 1
            elif t.status in (core.QUEUED, core.RUNNING):
                self.manager.pause(t)
                n += 1
        pc = self._pan_counts()
        if pc['running'] + pc['queued']:
            self.pan.call('pauseAll')
            n += pc['running'] + pc['queued']
        more = f'正在录的 {live} 个直播没有停（要停就点它的「结束录制」）' if live else ''
        self.notify('，'.join(x for x in (f'已暂停 {n} 个任务' if n else '', more) if x) or '没有进行中的任务')

    def _resume_all(self):
        n = 0
        for t in list(self.manager.tasks):
            if t.status == core.PAUSED:
                self.manager.resume(t)
                n += 1
        pc = self._pan_counts()
        if pc['paused']:
            self.pan.call('resumeAll')
            n += pc['paused']
        self.notify(f'已继续 {n} 个任务' if n else '没有暂停的任务')

    def _clear_finished(self):
        for t in list(self.manager.tasks):
            if t.status in (core.DONE, core.EXISTS, core.CANCELED):
                self._remove_task(t)
        self._pan_clear_finished()

    def _on_status_changed(self, task, prev):
        task_events.on_status_changed(self, task, prev, QSystemTrayIcon.Warning)

    def _first_time_hint(self, task):
        """第一次下到弹幕版（原视频没留）、第一次下到字幕：在任务下面说明一下，以后不再提。一次只说一件，弹幕版先说"""
        s = self.settings
        if not s.burn_hint_shown and 'burned' in task.extras and task.filepath == task.burned_path:
            task.hint, shown = 'burned', 'burn_hint_shown'
        elif not s.sub_hint_shown and not task.subs_embedded and any(x not in ('danmaku', 'burned') for x in task.extras):
            task.hint, shown = 'subs', 'sub_hint_shown'
        else:
            return
        setattr(s, shown, True)
        self.setting_changed(shown)

    def _download_recorded(self, task):
        key = video_key(task.video.info)
        for r in self.rows.values():
            if r.video and video_key(r.video.info) == key:
                self._update_badge(r)
        self._refresh_sidebar(300)          # 一批任务同时完成：合并成一次刷新
        if self.page == 'history':
            self._refresh_history()

    def _check_all_done(self):
        if any(t.status in (core.QUEUED, core.RUNNING, core.MERGING) for t in self.manager.tasks):
            return
        if not self._batch_done:
            return
        n, self._batch_done = self._batch_done, 0
        failed = sum(1 for t in self.manager.tasks if t.status == core.FAILED)
        msg = f'全部下载完成，共 {n} 个' + (f'，{failed} 个失败' if failed else '')
        self.notify(msg, 'ok')
        if self.settings.notify_done and not self.isActiveWindow() and n > 1:
            self._tray_message('全部下载完成', msg)
        if self.settings.notify_sound:
            try:
                import winsound
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
            except Exception as fallback:  # noqa: BLE001
                logging.getLogger(__name__).info('系统提示音不可用：%s', type(fallback).__name__)
                QApplication.beep()
        if self.settings.open_dir_when_done:
            self._open_dir()

    # ------------------------------------------------------------ 托盘 / 系统通知
    def _setup_tray(self):
        self.tray = None
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        self.tray = QSystemTrayIcon(QIcon(app_icon_path()) if app_icon_path() else self.windowIcon(), self)
        self.tray.setToolTip(APP_NAME)
        menu = QMenu(self)
        show = QAction('显示主窗口', self)
        show.triggered.connect(self._show_from_tray)
        clip = QAction('解析剪贴板里的链接', self)
        clip.triggered.connect(self._hotkey_parse)
        quit_ = QAction('退出', self)
        quit_.triggered.connect(self._quit)
        menu.addAction(show)
        menu.addAction(clip)
        menu.addSeparator()
        menu.addAction(quit_)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(
            lambda reason: self._show_from_tray() if reason == QSystemTrayIcon.Trigger else None)
        self.tray.messageClicked.connect(self._show_from_tray)
        self.tray.show()

    def _show_from_tray(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    @staticmethod
    def _live_note(active):
        """退出前提醒：正在录的直播怎么办"""
        if not any(t.live and t.status == core.RUNNING for t in active):
            return ''
        return '\n正在录的直播会停在这里，录到的留着（.ts 文件，PotPlayer、VLC 能放）；想存成 MP4 就先点「结束录制」。'

    def _quit(self):
        self._really_quit = True
        self.close()

    def _hotkey_parse(self):
        """全局快捷键 / 托盘菜单：弹出窗口并解析剪贴板里的链接。"""
        self._show_from_tray()
        text = QGuiApplication.clipboard().text()
        self._last_clip = text
        self._hide_clip_bar()

        def submitted(res):
            if res is None:
                self.notify(core.no_link_reason(text) or '剪贴板里没有链接', 'error')
                return
            self._notify_submitted(res)

        self._submit_text(text, submitted)

    def _apply_hotkey(self, silent=False):
        seq = (self.settings.hotkey or '').strip()
        if not seq:
            self.hotkey.unregister()
            return
        if not self.hotkey.register(seq):
            msg = f'全局快捷键 {seq} 注册失败（可能被其它程序占用），可在设置里换一个'
            self._append_log('warning', msg)
            if not silent:
                self.notify(msg, 'error')
            else:
                QTimer.singleShot(1500, lambda: self.notify(msg, 'error'))

    def _secure_cookies(self):
        """把数据文件夹里的明文登录信息加密保存（旧版本留下的、用户手动放进 cookies 文件夹的）。"""
        def work():
            try:
                core.adopt_stray_cookie_files()
                core.folder_cookies()
            except Exception as e:  # noqa: BLE001
                log.warning('加密登录信息失败: %s', e)
        threading.Thread(target=work, daemon=True).start()

    def _task_menu(self, task, pos):
        m = ui.popup_menu(self)
        ic = lambda name: icons.icon(name, c('text2'))   # noqa: E731
        if task.status in (core.DONE, core.EXISTS):
            m.addAction(ic('play_circle'), '打开文件', lambda: self._open_file(task))
            if task.burned_path and os.path.exists(task.burned_path) and task.filepath and task.filepath != task.burned_path:
                m.addAction(ic('film'), '打开原视频（不带弹幕）', lambda: os.startfile(task.filepath))
        m.addAction(ic('folder'), '打开所在文件夹',
                    lambda: reveal_in_explorer(task.filepath or task._expected_name or task.out_dir))
        if task.status == core.FAILED and task.files.dump()['files']:
            m.addAction(ic('trash'), '清理临时文件并移除', lambda: self._discard_failed(task))
        if task.status in (core.FAILED, core.CANCELED, core.PAUSED):
            m.addAction(ic('refresh'), '重新录' if task.live else '重试 / 继续', lambda: self.manager.resume(task))
        m.addAction(ic('copy'), '复制原链接', lambda: QGuiApplication.clipboard().setText(task.video.url))
        if task.error_raw:
            m.addAction(ic('copy'), '复制错误信息', lambda: QGuiApplication.clipboard().setText(logsafe.redact(task.error_raw)))
        if task.status in (core.DONE, core.EXISTS):
            self.cloud_task_menu(m, task)
            if self.cloud and (self.cloud.group_state(task.cloud_group) or ('',))[0] == 'failed':
                m.addAction(ic('refresh'), '重试上传到云盘', lambda: self.cloud_retry(task.cloud_group))
        if task.status not in (core.RUNNING, core.MERGING, core.QUEUED, core.PAUSED):
            m.addSeparator()
            m.addAction(ic('trash'), '从列表移除', lambda: self._remove_task(task))
        m.exec(pos)

    # ------------------------------------------------------------ 目录 / 设置
    def _choose_dir(self):
        d = QFileDialog.getExistingDirectory(self, '选择保存位置', self.settings.download_dir)
        if d:
            self._set_dir(os.path.normpath(d))

    def _set_dir(self, d):
        d = os.path.normpath(d)
        if not ui.use_folder(self, d, default=True):
            return False
        self._update_folder_btn()
        self.notify('新任务将保存到这个目录')
        return True

    def _open_dir(self):
        d = self.settings.download_dir
        os.makedirs(d, exist_ok=True)
        os.startfile(d)

    def _open_settings(self, page=None):
        if self.settings_panel is None:
            self.settings_panel = SettingsPanel(self.central, self)
        self.settings_panel.open_at(page)

    def setting_changed(self, key, old=None):
        """设置面板里改了某一项（立即生效）。"""
        s = self.settings
        if key == 'show_hdr' and self.chip_hdr.isChecked() != s.show_hdr:      # 设置里改的：同步输入框下的开关
            self.chip_hdr.blockSignals(True)
            self.chip_hdr.setChecked(s.show_hdr)
            self.chip_hdr.blockSignals(False)
            self.chip_hdr.update()
        if key in ('codec_preference', 'show_hdr'):
            for row in self.rows.values():
                if row.state == 'ok':
                    row.video.options = core.build_options(row.video.info, s.codec_preference, hdr=s.show_hdr)
                    self._render_result(row)
        elif key == 'sub_langs':
            for row in self.rows.values():
                if row.state == 'ok':
                    self._render_result(row)
        elif key in ('save_cover', 'save_danmaku', 'save_subs') or (key == 'cloud_upload' and self.chip_cloud):
            chip = {'save_cover': self.chip_cover, 'save_danmaku': self.chip_dm, 'save_subs': self.chip_sub,
                    'cloud_upload': self.chip_cloud}[key]
            chip.blockSignals(True)
            chip.setChecked(getattr(s, key))
            chip.blockSignals(False)
            chip.update()
            if key == 'save_danmaku':
                self._sync_danmaku()
        elif key in ('burn_danmaku', 'keep_original'):
            self._sync_danmaku()
        elif key == 'max_concurrent':
            self.manager._schedule()
        elif key == 'hotkey':
            if (s.hotkey or '') != self.hotkey.current:
                self._apply_hotkey()
        elif key == 'nickname':
            if self.parse_stack.currentIndex() == 0:
                self._new_greeting()
            self._update_account()
        elif key == 'download_dir':
            self._update_folder_btn()
        elif key == 'show_tips':
            ui.set_tips(s.show_tips)
            self._refresh_sidebar()
        elif key == 'proxy':
            self._pan_apply_proxy()
            self.tg_apply_proxy()
        elif key == 'login_browser':
            browser.prefer(s.login_browser)
            if self.settings_panel is not None:
                self.settings_panel.refresh_sites()
        elif key == 'douyin_live':
            core.page_fetch = _page_fetch if s.douyin_live else None
        elif key == 'avatar':
            self._update_account()
            if self.settings_panel is not None:
                self.settings_panel.refresh_avatar()
            self.notify('头像已更新' if avatar.exists() else '已移除头像')
            return
        self._save_settings()

    def _save_settings(self):
        try:
            self.settings.save()
        except OSError as e:
            log.warning('保存设置失败: %s', e)

    def _minute_tick(self):
        """每分钟一次：发现定时器「断档」（电脑睡了一觉）就补做醒来要做的事；再看要不要定期查新版本。"""
        now = time.time()
        gap, self._last_tick = now - self._last_tick, now
        if gap > 180:
            self._on_system_resume()
        self._periodic_checks()

    def _on_system_resume(self):
        """电脑从睡眠 / 休眠中醒来。刚醒来时网络一般还没连上（Wi-Fi 要重新连几秒），过 10 秒再查 B站登录。
        以前醒来那一刻 4 小时的定时器补跑、正好没网，左下角就一直显示「网络不通」，要再等 4 小时才会重查。"""
        now = time.monotonic()
        if now - self._resumed_at < 60:
            return                  # 系统的通知和定时器断档可能各报一次
        self._resumed_at = now
        self._last_tick = time.time()
        log.info('电脑从睡眠 / 休眠中醒来')
        if bilibili.is_logged_in():
            self._bili_fails = 0
            self._bili_retry.start(10 * 1000)

    def _periodic_checks(self):
        """电脑常常是睡眠 / 休眠而不是关机，软件一开就是好几天，启动时查的那一次之后就再没查过新版本：
        超过 12 小时没查软件新版本、20 小时没查解析内核，就再查一次（刚醒来的一分半钟内不查，网络可能还没好）。"""
        if time.monotonic() - self._resumed_at < 90:
            return
        now = time.time()
        s = self.settings
        if s.check_app_update and self._app_rel is None and now - self._app_checked > 12 * 3600:
            self._check_app_update(clean=False)
        if (s.check_core_update and not self._core_pending and not self._core_updating
                and now - self._core_checked > 20 * 3600):
            self._check_core_update()

    # ------------------------------------------------------------ 剪贴板
    def _on_app_state(self, state):
        if state == Qt.ApplicationActive:
            self._refresh_greeting()
            self._bili_recheck_soon()
        if state != Qt.ApplicationActive or not self.settings.auto_parse_clipboard:
            return
        text = QGuiApplication.clipboard().text()
        if not text or text == self._last_clip:
            return
        self._last_clip = text
        text = core.unwrap_links(text, bare=False)
        known = {r.url for r in self.rows.values()}
        urls = [u for u in core.extract_urls(pan.without_magnets(text)) + pan.magnet_links(text) if u not in known]
        if not urls:
            return
        self._clip_urls, self._clip_text = urls, text
        self.clip_label.set_full_text(f'剪贴板里有新链接：{urls[0]}' if len(urls) == 1
                                      else f'剪贴板里有 {len(urls)} 个新链接：{urls[0]} …', '\n'.join(urls))
        self.clip_icon.setPixmap(icons.pixmap('clipboard', c('text3'), 16))
        self.clip_bar.show()
        QTimer.singleShot(0, self._place_toast)

    def _parse_clip(self):
        text, self._clip_urls, self._clip_text = getattr(self, '_clip_text', ''), [], ''
        self._hide_clip_bar()

        def submitted(res):
            if res is not None:
                self._notify_submitted(res)

        self._submit_text(text, submitted)

    def _hide_clip_bar(self):
        self.clip_bar.hide()
        QTimer.singleShot(0, self._place_toast)

    # ------------------------------------------------------------ 日志 / 状态
    def _append_log(self, level, msg):
        if level == 'info' and msg.startswith('[任务') and '[download]' in msg and '%' in msg:
            return
        msg = logsafe.redact(msg)       # 签名参数、Cookie、Windows 用户名打码（日志是给用户复制出去反馈问题用的）
        prefix = {'warning': '[警告] ', 'error': '[错误] '}.get(level, '')
        self.log_view.appendPlainText(prefix + msg)
        getattr(log, 'error' if level == 'error' else 'warning' if level == 'warning' else 'info')(msg)

    def _refresh_status(self):
        if core.startup_log:            # 界面接上日志之前产生的消息（如内核自检）
            msgs, core.startup_log[:] = list(core.startup_log), []
            for level, msg in msgs:
                self._append_log(level, msg)
        if core.imported_plain:
            names, core.imported_plain[:] = list(core.imported_plain), []
            self._append_log('info', '这些 cookies 文件已加密保存，明文文件已删除：' + '、'.join(names))
            self._cookies_imported(names)
        # 窗口缩到托盘 / 最小化时没人看：每 3 秒统计一次就够了（只更新托盘提示），回来时恢复
        hidden = not self.isVisible() or self.isMinimized()
        want = 3000 if hidden else 600
        if self.timer.interval() != want:
            self.timer.setInterval(want)
        tasks = self.manager.tasks
        running = [t for t in tasks if t.status in (core.RUNNING, core.MERGING)]
        queued = sum(1 for t in tasks if t.status == core.QUEUED)
        done = sum(1 for t in tasks if t.status in (core.DONE, core.EXISTS))
        failed = sum(1 for t in tasks if t.status == core.FAILED)
        paused = sum(1 for t in tasks if t.status == core.PAUSED)
        speed = sum(t.speed or 0 for t in running if t.status == core.RUNNING)
        pc = self._pan_counts()
        processing = sum(t.status == core.MERGING for t in running)
        n_run = len(running) - processing + pc['running']
        queued += pc['queued']
        done += pc['done']
        failed += pc['failed']
        paused += pc['paused']
        speed += self.pan.total_speed or 0
        now = time.monotonic()
        if now - self._awake_at > 20 and (speed or any(t.status == core.MERGING for t in running)):
            self._awake_at = now
            proc_job.stay_awake()
        active = n_run + processing + queued
        summary = f'下载中 {n_run} 个' if n_run else ''
        if processing:
            summary += (' · ' if summary else '') + f'处理中 {processing} 个'
        if speed:
            summary += f' · {fmt_speed(speed)}'
        if self.tray:
            tip = APP_NAME + ('\n' + (summary or '下载中 0 个') +
                              (f' · 等待 {queued} 个' if queued else '') if active else '')
            if tip != getattr(self, '_tray_tip', None):
                self._tray_tip = tip
                self.tray.setToolTip(tip)
        if hidden:
            return
        parts = [f'下载中 {n_run}']
        if processing:
            parts.append(f'处理中 {processing}')
        parts.extend((f'等待 {queued}', f'完成 {done}'))
        if paused:
            parts.append(f'暂停 {paused}')
        if failed:
            parts.append(f'失败 {failed}')
        if speed:
            parts.append(fmt_speed(speed))
        self.tasks_status.set_full_text('  ·  '.join(parts) + f'　　保存到 {self.settings.download_dir}')
        self.nav_tasks.set_badge(str(active) if active else '')
        if now - self._greet_checked >= 60:      # 问候语：时段变了才换，一分钟看一次就够
            self._greet_checked = now
            self._refresh_greeting()
        self.parse_status.setText(summary)

    def closeEvent(self, event):
        if getattr(self, '_shutting_down', False):
            event.accept()
            return
        self.settings.window_geometry = bytes(self.saveGeometry().toBase64()).decode()
        if not self._really_quit and self.settings.close_to_tray and self.tray:
            # 缩小到托盘：下载继续
            event.ignore()
            self.hide()
            self._save_settings()
            self._save_tasks()
            if not self.settings.tray_hint_shown:
                self.settings.tray_hint_shown = True
                self._save_settings()
                self._tray_message(APP_NAME, '软件已缩小到托盘，下载会继续进行。\n'
                                             f'按 {self.settings.hotkey or "托盘菜单"} 可以解析剪贴板里的链接；'
                                             '右键托盘图标选「退出」才会真正退出。')
            return
        self._really_quit = False
        active = [t for t in self.manager.tasks if t.status in (core.RUNNING, core.MERGING, core.QUEUED)]
        pc = self._pan_counts()
        n_pan = pc['running'] + pc['queued']
        if (active or n_pan) and not self._force_quit:
            what = '重启' if self._restart_pending else '退出'
            if not ui.confirm(self, f'还有 {len(active) + n_pan} 个任务没下完，确定{what}吗？',
                              '已下载的部分会保留：视频下次下载同一清晰度时自动续传，网盘文件下次打开软件自动继续。' + self._live_note(active),
                              ok=what, danger=True):
                event.ignore()
                return
        event.accept()
        self._shutdown()

    def _shutdown(self):
        """已经确认退出或系统正在注销。只执行一次，收尾共用一个截止时间。"""
        if getattr(self, '_shutting_down', False):
            return
        self._shutting_down = True
        deadline = time.monotonic() + 8
        if getattr(self, '_guard_exit', False):
            _arm_exit_timeout()
        self.settings.window_geometry = bytes(self.saveGeometry().toBase64()).decode()
        self.hide()
        if self.tray:
            self.tray.hide()
        self.hotkey.unregister()
        self.manager.pause_for_exit()
        for pool in (self.parser.pool, self.parser.slow, self._io, self.thumbs.pool,
                     self.gallery_images.pool, self.library_covers.pool if self.library_covers else None):
            if pool is not None:
                pool.shutdown(wait=False, cancel_futures=True)

        def finish(fn):
            try:
                fn()
            except Exception:
                log.exception('退出时收尾失败：%s', fn)

        # 让引擎尽早开始写任务。下面的后台操作都不读写界面控件。
        jobs = [self.pan.stop, self._stream_sniffer_shutdown]  # [stream-sniffer]
        if self.cloud:
            jobs.append(self.cloud.flush)
        for name in ('app.browser', 'app.webpage'):
            if name in sys.modules:
                jobs.append(sys.modules[name].shutdown)
        threads = [threading.Thread(target=finish, args=(fn,), daemon=True, name='shutdown') for fn in jobs]
        for thread in threads:
            thread.start()
        finish(self._save_tasks)
        finish(self._save_settings)
        for thread in threads:
            thread.join(max(0, deadline - time.monotonic()))
        if self._restart_pending:
            self._restart_pending = False
            self._spawn_self()
        QApplication.instance().quit()


def _arm_exit_timeout():
    # Python 退出时还会等线程池中正在执行的任务。Windows 到时只结束本进程，
    # 不走已停止其他线程后仍会触发 Qt 清理的 CRT 退出路径。
    if sys.platform == 'win32':
        import ctypes
        terminate = ctypes.windll.kernel32.TerminateProcess
        timer = threading.Timer(9, terminate, args=(ctypes.c_void_p(-1), 0))
        timer.daemon = True
        timer.start()


def _setup_logging():
    log_dir = os.path.join(DATA, 'logs')
    try:
        os.makedirs(log_dir, exist_ok=True)
        handler = RotatingFileHandler(os.path.join(log_dir, 'app.log'), maxBytes=1_000_000, backupCount=2,
                                      encoding='utf-8')
        handler.setFormatter(logsafe.Formatter('%(asctime)s %(levelname)s %(message)s'))
        log.addHandler(handler)
        log.setLevel(logging.INFO)
    except OSError:
        pass


def setup_app(argv):
    app = QApplication(argv)
    app.setApplicationName(APP_NAME)
    zh = QTranslator(app)           # 输入框右键菜单（撤销、复制、粘贴…）这些 Qt 自带的文字，不装翻译就是英文
    if zh.load('qtbase_zh_CN', QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)):
        app.installTranslator(zh)
    # Fusion 外面再包一层：日志、列表、下拉框这些原生滚动条也画成 Claude 款（和自绘滚动区的一样）
    app._fluent_style = ui.FluentStyle('Fusion')
    app.setStyle(app._fluent_style)
    _fs = Settings.load()
    theme.set_font_prefs(_fs.font_scale, _fs.side_font_scale, _fs.font_latin, _fs.font_cjk, _fs.font_serif)
    theme.load_fonts()
    f = QFont()
    f.setFamilies(theme.ui_families())      # 英文 VDSans，中文微软雅黑（和 Claude 一样）；设置 → 字体 里可以换
    f.setPixelSize(theme.fs(13))
    f.setHintingPreference(QFont.PreferNoHinting)
    app.setFont(f)
    _s = Settings.load()
    theme.apply(app, _s.theme, oled=_s.dark_oled)
    app._chrome = ui.ChromeFilter(app)
    app.installEventFilter(app._chrome)
    try:     # 跟随系统深浅色
        QGuiApplication.styleHints().colorSchemeChanged.connect(
            lambda _: theme.mode() == 'system' and theme.apply(app))
    except Exception as fallback:  # noqa: BLE001
        logging.getLogger(__name__).info('跟随系统主题失败：%s', type(fallback).__name__)
    if app_icon_path():
        app.setWindowIcon(QIcon(app_icon_path()))
    return app


# 任务栏分组、系统通知都认这个 ID；沿用旧名字（改了的话已经固定到任务栏的图标就认不出了）。
# 通知最上面那行的软件名和小图标，Windows 是去开始菜单里找带这个 ID 的快捷方式（安装包建的快捷方式带上了，
# 见 installer.iss）；找不到就直接显示 ID 原文「VideoDownloader.App」（绿色版、源码运行）。
# 注册表 HKCU\Software\Classes\AppUserModelId\<ID> 里登记名字对托盘通知不起作用（实测过）
APP_ID = 'VideoDownloader.App'


def run(instance=None):
    _setup_logging()
    if sys.platform == 'win32':
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
        except Exception as fallback:  # noqa: BLE001
            logging.getLogger(__name__).info('设置任务栏标识失败：%s', type(fallback).__name__)
    def excepthook(etype, value, tb):
        try:
            msg = logsafe.redact(''.join(traceback.format_exception(etype, value, tb)))
            log.error('未处理的异常:\n%s', msg)
            if sys.__stderr__:
                sys.__stderr__.write(msg)
        finally:
            # Qt 画图时报错，堆栈引用可能让 QPainter 一直留到窗口销毁。
            if tb is not None:
                traceback.clear_frames(tb)
            sys.last_exc = sys.last_value = sys.last_traceback = None

    def thread_error(args):
        if args.exc_type is not SystemExit:
            log.error('后台线程 %s 出错', args.thread.name if args.thread else '?',
                      exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    sys.excepthook = excepthook
    threading.excepthook = thread_error
    app = setup_app(sys.argv)
    app.setQuitOnLastWindowClosed(False)    # 关窗口只是缩小到托盘，由「退出」来真正退出
    proc_job.install()                      # 之后启动的 ffmpeg、网盘引擎等子进程跟着软件一起退出
    proc_job.free_children()                # 打开的播放器等不用我们的 DLL
    win = MainWindow(instance)
    win._guard_exit = True
    app.commitDataRequest.connect(lambda _session: win._shutdown())
    app.aboutToQuit.connect(win._shutdown)
    win.show()
    if instance is not None:
        activation_timer = QTimer(win)
        activation_timer.timeout.connect(
            lambda: win._show_from_tray() if instance.activation_requested() else None)
        activation_timer.start(150)
    sys.exit(app.exec())


# 原先可从 gui 导入的名字保持不变。
__all__ = (
    'datetime', 'json', 'logging', 'os', 'subprocess', 'sys', 'threading', 'time', 'traceback', 'weakref',
    'ThreadPoolExecutor', 'RotatingFileHandler', 'shiboken6', 'QByteArray', 'QEvent', 'QLibraryInfo', 'QObject',
    'QPoint', 'QRectF', 'QSize', 'Qt', 'QTimer', 'QTranslator', 'QUrl', 'Signal', 'QAction', 'QActionGroup',
    'QDesktopServices', 'QFont', 'QFontMetrics', 'QGuiApplication', 'QIcon', 'QKeySequence', 'QPainter',
    'QShortcut', 'QApplication', 'QFileDialog', 'QFrame', 'QHBoxLayout', 'QLabel', 'QLineEdit', 'QMainWindow',
    'QMenu', 'QPlainTextEdit', 'QPushButton', 'QSizePolicy', 'QStackedWidget', 'QSystemTrayIcon', 'QVBoxLayout',
    'QWidget', 'collection', 'comments', 'explain', 'help_guide', 'APP_NAME', 'APP_VERSION', 'avatar', 'bilibili',
    'browser', 'core', 'core_update', 'greetings', 'icons', 'pan', 'proc_job', 'runtime_update', 'logsafe',
    'task_events', 'task_store', 'theme', 'ui', 'BiliLoginDialog', 'DATA', 'ROOT', 'Settings', 'ffmpeg_dir',
    'EpisodeDialog', 'FolderDialog', 'TextDialog', 'CloudMixin', 'task_cloud_text', 'PanMixin', 'SearchPanel',
    'PAN', 'VIDEO', 'History', 'video_key', 'GlobalHotkey', 'SectionDialog', 'SettingsPanel', 'c', 'CAPTION_W',
    'TITLE_H', 'Frameless', 'SniffMixin', 'TgMixin', 'is_tg_url', 'Card', 'Chip', 'Combo', 'Composer', 'HLine',
    'IconButton', 'NavItem', 'PlatformTag', 'ProgressLine', 'SelectButton', 'Spark', 'sync_layout', 'CoverDialog',
    'CoverView', 'ElidedLabel', 'ShrinkLabel', 'ThumbLoader', 'cover_url', 'save_cover_bytes', 'log', 'GITHUB_URL',
    'RETRY_PATH', 'PRESETS', 'AUDIO_PRESETS', 'PRESET_BY_KEY', 'PROGRESS_STATE', 'COLUMN', 'fmt_duration',
    'fmt_speed', 'fmt_ago', 'greeting', 'reveal_in_explorer', 'app_icon_path', 'set_btn_icon', 'button', 'label',
    'restyle', 'clear_widget', 'centered', 'scroll_area', 'Bridge', 'will_burn', 'danmaku_tag', 'danmaku_chip_tip',
    'ResultRow', 'ResultCard', 'TaskView', 'TaskHint', 'HistoryRow', 'ParseRow', 'AccountButton', 'MainWindow',
    'setup_app', 'APP_ID', 'run',
)
