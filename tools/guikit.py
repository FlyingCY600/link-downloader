"""界面测试用的「假舞台」（自己不是测试）：不用屏幕，真的建一个主窗口，外面的东西（网络、别的程序、引擎、浏览器）都换成假的。

    import guikit as kit
    class XTest(kit.Smoke): ...        # 每个测试前回到刚打开软件的样子，做完看有没有冒出毛病
    kit.WIN                            # 主窗口
    kit.step(做一件事, (弹窗类, 在里面做什么))   # 应当依次弹出这些弹窗：画一遍、做动作、按 Esc 关掉
    kit.menu(打开菜单)                  # 每一项都点一遍
    kit.click_all(造一张卡片)            # 里面每个按钮、能点的东西都点一遍，点没了就再造一张接着点
    if __name__ == '__main__': kit.main()       # 不用 unittest.main()，见 main 的说明

Qt 会把槽函数、画图、后台线程里的错吞掉：软件不崩，只是点了没反应。所以这里把没接住的异常、WARNING 以上的日志、Qt 自己的报错
都记进 TROUBLE，clean() 看到有就算没过。想连网、想开别的程序、点了一个什么都没接的按钮、给假函数的参数和真的对不上，也记进去。

看得见的字（按钮、菜单项、标签）另外有一份名单 gui_items.txt：少了一样、多了一样、灰了，那个测试就不过。
界面真的改了：设 VD_ITEMS=save 把 test_gui_smoke.py 整份跑一遍，名单会重新写，再用 git diff 看一眼变的是不是你改的。
"""
import base64
import contextlib
import copy
import ctypes
import faulthandler
import functools
import importlib.util
import inspect
import json
import logging
import os
import platform
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import types
import unittest
from concurrent.futures import thread as thread_pool
from unittest import mock

from testkit import ROOT, sandbox

BOX = sandbox()
DATA = os.path.join(BOX, 'VideoDownloader')
SAVE = os.path.join(BOX, '下载')
APPDIR = os.path.join(ROOT, 'app')
SHOTS = os.environ.get('VD_SHOTS', '')          # 设成一个文件夹：看过的每一页、每个弹窗都存一张图（改界面前后各跑一遍可以对着看）
HAVE_QT = bool(importlib.util.find_spec('PySide6'))     # 没装时这个模块也能 import，用它的测试自己写 @needs('PySide6') 跳过

QUIET = {'hotkey': '', 'tour_shown': True, 'check_app_update': False, 'check_core_update': False, 'download_dir': SAVE,
         'close_to_tray': False}                # 不抢快捷键、不弹新手引导；点关闭就是退出，不缩到托盘里
POPEN = subprocess.Popen.__init__               # 搭台以后不许开程序；真的要开的测试用它换回来

APP = WIN = ENGINE = None
TROUBLE = []            # 冒出来的毛病
OPENED = []             # 想用别的程序打开的文件、网页（只记下来，不真的打开）
FILES = []              # 选文件的窗口要「选中」哪些
BILI_QR = ['waiting']   # 问 B站「扫了没有」时回什么
SEEN = set()            # 真的开过的弹窗：模块.类名
LIST = os.path.join(ROOT, 'tools', 'gui_items.txt')         # 每个测试里应当看得见哪些字
SAVE_LIST = os.environ.get('VD_ITEMS') == 'save'
WORDS = {}              # 这一条测试里看得见的：(在哪一类东西上, 按钮 / 菜单 / 文字……, 字)。用字典，记得先后

if HAVE_QT:
    os.environ['QT_QPA_PLATFORM'] = 'offscreen'
    if SHOTS:
        os.environ['QT_QPA_FONTDIR'] = os.path.join(os.environ.get('WINDIR', ''), 'Fonts')      # 存图时要有中文字
    os.makedirs(DATA, exist_ok=True)
    os.makedirs(SAVE, exist_ok=True)
    # 先写好设置再 import app
    with open(os.path.join(DATA, 'config.json'), 'w', encoding='utf-8') as _f:
        json.dump(QUIET, _f)
    import requests
    import shiboken6
    from PySide6.QtCore import (
        SIGNAL, QBuffer, QEvent, QEventLoop, QIODevice, QMetaMethod, QObject, QPoint, QPointF, QProcess, Qt, QTimer, QtMsgType, Signal,
        qInstallMessageHandler,
    )
    from PySide6.QtGui import QColor, QDesktopServices, QEnterEvent, QGuiApplication, QImage, QMouseEvent, QWheelEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import (
        QAbstractButton, QAbstractSlider, QAbstractSpinBox, QComboBox, QDialog, QFileDialog, QLabel, QLineEdit, QMenu, QPlainTextEdit, QTextEdit,
        QWidget,
    )

    from app import (
        app_update, bili_lists, bilibili, browser, collection, comments, core, core_update, explain, gui, library_ui,
        page_sniff, pan, pan_ui, runtime_update, sniffer, titlebar, ui,
    )


# ------------------------------------------------------------ 收毛病
def trouble(kind, text):
    TROUBLE.append(f'[{kind}] {str(text).strip()}')


def _error_text(etype, value, tb):
    return ''.join(traceback.format_exception(etype, value, tb))


def _paint_safely(paint):
    """包住 paintEvent：画到一半出错，记下来，并且当场让 QPainter 收笔。
    不包的话错误里带着那支还没收的笔，画布先没了，整个程序跟着崩掉，看不到错在哪"""
    @functools.wraps(paint)
    def run(self, event):
        try:
            paint(self, event)
        except Exception as e:  # noqa: BLE001
            trouble('画图出错', _error_text(type(e), e, e.__traceback__))
            traceback.clear_frames(e.__traceback__)
    return run


def app_files():
    """相对 app 的模块名 → 源文件，包括子包本身。"""
    files = {}
    for root, _, paths in os.walk(APPDIR):
        for file in sorted(paths):
            if file.endswith('.py') and file != '__main__.py':
                path = os.path.join(root, file)
                name = os.path.relpath(path, APPDIR)[:-3].replace(os.sep, '.')
                files[name.removesuffix('.__init__')] = path
    return files


def app_modules():
    """app/ 里的每个模块：名字 → 模块"""
    names = app_files()
    return {n: importlib.import_module('app' if n == '__init__' else f'app.{n}') for n in names}


def _who():
    """是 app/ 里哪一处在调用"""
    return ' ← '.join(f'{os.path.basename(f.filename)}:{f.lineno} {f.name}'
                      for f in reversed(traceback.extract_stack()) if f.filename.startswith(APPDIR))


class LogTrap(logging.Handler):
    """软件自己记下来的警告和错误：后台干活出错时只写日志，界面上看不出来"""

    def emit(self, rec):
        trouble('日志', rec.getMessage() + ('\n' + _error_text(*rec.exc_info) if rec.exc_info else ''))


# 没有屏幕时 Qt 自己会说的几句，和软件无关：没有系统字体、不能把窗口提到最前面之类
QT_FINE = re.compile(r'Cannot find font directory|Qt no longer ships fonts|FT_New_Face failed|This plugin does not support')


def _qt_message(kind, _ctx, text):
    if kind not in (QtMsgType.QtDebugMsg, QtMsgType.QtInfoMsg) and not QT_FINE.search(text):
        trouble('Qt', text)


def clean(where):
    """到这一步为止有没有冒出毛病"""
    if TROUBLE:
        got = '\n'.join(dict.fromkeys(TROUBLE))
        TROUBLE.clear()
        raise AssertionError(f'{where}：\n{got}')


@contextlib.contextmanager
def expect(pattern):
    """这里面本来就会记一条这样的日志（比如解析失败）：记了不算毛病，没记反而不对"""
    clean('在这之前')
    yield
    spin()
    hits = [t for t in TROUBLE if re.search(pattern, t)]
    if not hits:
        raise AssertionError(f'应当记一条「{pattern}」，没有：{TROUBLE}')
    TROUBLE[:] = [t for t in TROUBLE if t not in hits]


# ------------------------------------------------------------ 换掉外面的东西
def deny(what, show):
    """换成这个：一调用就记成毛病，再报错"""
    def stop(*a, **k):
        trouble(what, f'{show(*a, **k)}\n  {_who()}')
        raise OSError(f'界面测试里不许{what}')
    return stop


def opened(what):
    """换成这个：只记进 OPENED，不真的做"""
    return lambda *a, **k: OPENED.append((what, *map(str, a))) or True


def same_args(obj, name, new):
    """假的也按真的那个的参数表来：多给、少给、名字写错，真的会报错，假的什么都收，就看不出来了"""
    old = getattr(obj, name)
    if not inspect.isfunction(old) or not old.__module__.startswith('app.'):
        return new
    want, where = inspect.signature(old), f'{old.__module__}.{old.__qualname__}'
    run = new.__func__ if isinstance(new, staticmethod) else new

    @functools.wraps(old)           # 看它的参数表，看到的也是真的那份
    def call(*a, **k):
        try:
            want.bind(*a, **k)
        except TypeError as e:
            trouble('参数对不上', f'{where}{want}：{e}\n  {_who()}')
        return run(*a, **k)
    return staticmethod(call) if isinstance(new, staticmethod) else call


def png(w=320, h=200, color='#c96442'):
    img = QImage(w, h, QImage.Format_RGB32)
    img.fill(QColor(color))
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    img.save(buf, 'PNG')
    return bytes(buf.data())


def data_uri(w, h):
    return 'data:image/png;base64,' + base64.b64encode(png(w, h)).decode()


class FakeImage:
    """requests.get 取回来的图片（封面、小图、头像）：假数据里的地址都在 https://a/ 下面，别的算想连网"""
    status_code, ok = 200, True

    def __init__(self, url, **_k):
        if not url.startswith('https://a/'):
            trouble('想连网', f'{url}\n  {_who()}')
        self.url, self.content = url, png()
        self.headers = {'Content-Type': 'image/png', 'Content-Length': str(len(self.content))}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def raise_for_status(self):
        pass

    def close(self):
        pass

    def iter_content(self, n=65536):
        for i in range(0, len(self.content), n):
            yield self.content[i:i + n]


def fake_extract(_opts, url, *_a, **_k):
    """解析：链接最后一段是 INFOS 里的名字（VIDEO 自己的网址也认：从下载记录里「重新解析」用的是它）"""
    key = 'video' if url == VIDEO['webpage_url'] else url.rsplit('/', 1)[-1]
    if key not in INFOS:
        raise RuntimeError(f'ERROR: [generic] {key}: HTTP Error 404: Not Found')
    return json.loads(json.dumps(INFOS[key]))


def fake_comments(self, *_a, **_k):
    path = os.path.join(SAVE, '评论.html')
    with open(path, 'w', encoding='utf-8') as f:
        f.write('<html></html>')
    return comments.Result(meta={'title': '标题', 'reply_total': 3}, comments=[], options=self.opts, out_dir=SAVE,
                           files={'html': path})


def fake_sniff(_url, on_change=None, _attach=None, **_k):
    """后台打开网页找视频"""
    sn = types.SimpleNamespace(title='网页标题', resources=SNIFFED.get('dynamic', []), drm=False)
    if _attach:
        _attach(sn)
    if on_change:
        on_change()
    return sn, {}


def fake_download(*_a, **_k):
    raise OSError('测试：下不动')            # 不能装作下好了：下好以后会真的启动安装程序、退出软件


def guard():
    """要换掉的：[(对象, 属性, 换成什么)]"""
    net = deny('想连网', lambda *a, **k: a[-1] if a else k)
    out = [
        # 网络：本机地址也拦（系统代理就在本机，连它等于上网了）。curl 不走 Python 的 socket，start() 里让它装作没装
        (socket.socket, 'connect', net), (socket.socket, 'connect_ex', net), (socket, 'getaddrinfo', net),
        (requests, 'get', FakeImage),
        # 开程序：换 __init__，不换整个类（yt_dlp 会继承它）。QProcess 是另一条路（设置里更新内核用它跑 pip）
        (subprocess.Popen, '__init__', deny('想开程序', lambda _self, args=(), *_a, **_k: args)),
        (QProcess, 'start', deny('想开程序', lambda *a: a[1:])),
        (os, 'startfile', opened('startfile')), (QDesktopServices, 'openUrl', opened('openUrl')),
        # 各页和控件也会直接导入这个函数，逐处替换，真正的进程启动仍由上面拦截。
        *((mod, 'reveal_in_explorer', opened('reveal')) for mod in app_modules().values()
          if vars(mod).get('reveal_in_explorer') is gui.reveal_in_explorer),
        (pan_ui, 'reveal', opened('reveal')),
        (gui, 'greeting', lambda name='', now=None: f'问候语，{name}' if name else '问候语'),        # 真的是随机挑一句
        (QFileDialog, 'getOpenFileName', lambda *_a, **_k: (FILES[0] if FILES else '', '')),
        (QFileDialog, 'getOpenFileNames', lambda *_a, **_k: (list(FILES), '')),
        (QFileDialog, 'getExistingDirectory', lambda *_a, **_k: FILES[0] if FILES else ''),
        # 窗口边框：没有屏幕时窗口句柄是 1、2 这样的小数字，不拿去调系统的接口
        (titlebar.Frameless, 'apply', lambda self: None), (ui, '_dwm', lambda *_a, **_k: None),
        # 菜单：换类上的 QMenu.exec 没有用（它同时是静态方法，PySide6 不照普通的办法找它），换 ui.popup_menu 造出来的那一个
        (ui, 'popup_menu', lambda parent=None, make=ui.popup_menu: _test_menu(make(parent))),
        # 引擎、下载
        (pan.Engine, 'start', lambda self, _dir: ENGINE.start(self)),
        (pan.Engine, '_send', lambda self, msg: ENGINE.answer(self, msg)),
        (core.DownloadManager, '_worker', lambda self, _task: None),
        # 解析
        (core, 'extract', fake_extract), (collection, 'probe', lambda info, *_a, **_k: info.get('collection')),
        (page_sniff, 'sniff_static', lambda _url, **_k: ('网页标题', SNIFFED.get('static', []))),
        (page_sniff, 'sniff_dynamic', fake_sniff), (comments.Fetcher, 'fetch', fake_comments),
        # 浏览器、B站登录
        (browser, 'available', lambda: True), (browser, 'find_browser', lambda *_a: ('C:/x/msedge.exe', 'Edge')),
        (browser, 'installed', lambda: [('Edge', 'C:/x/msedge.exe'), ('Chrome', 'C:/x/chrome.exe')]),
        (browser, 'open_plain', lambda *_a, **_k: None), (browser, 'plain_open', lambda: True),
        (browser, 'close_plain', lambda *_a, **_k: None), (browser, 'read_cookies', lambda *_a, **_k: []),
        *[(login, name, new) for login in (bilibili.TvQrLogin, bilibili.QrLogin) for name, new in
          (('generate', lambda self: 'https://a/scan'), ('poll', lambda self: (BILI_QR[0], '')))],
        (bilibili, 'account_info', lambda *_a, **_k: {'name': '小明', 'vip': True, 'vip_label': '大会员', 'expired': False}),
        (bili_lists, 'my_collection', lambda *_a, **_k: collection_info(sources=True)),
        # 更新：都当作已经是最新的
        (core_update, 'latest_version', lambda *_a, **_k: (core_update.current_version(), '')),
        (core_update, 'update_frozen', lambda *_a, **_k: ('1', '1', False)),
        (runtime_update, 'check_update', lambda *_a, **_k: None), (runtime_update, 'install', fake_download),
        (app_update, 'check', lambda *_a, **_k: None), (app_update, 'download_installer', fake_download),
        # 读视频文件
        (gui, 'ffmpeg_dir', lambda: os.path.join(BOX, 'ffmpeg')), (library_ui, 'probe', lambda *_a, **_k: MEDIA),
        (library_ui.LibraryCovers, '_from_video', staticmethod(lambda *_: QImage.fromData(png()))),
    ]
    with contextlib.suppress(ImportError):
        import winsound
        out.append((winsound, 'MessageBeep', opened('beep')))
    return out


# ------------------------------------------------------------ 假数据
def _format(h):
    return {'format_id': str(h), 'height': h, 'width': h * 16 // 9, 'vcodec': 'avc1', 'acodec': 'mp4a', 'ext': 'mp4',
            'url': 'https://a/v.mp4', 'filesize': h * 60000, 'protocol': 'https'}


_SUB = [{'url': 'x', 'ext': 'srt'}]
VIDEO = {'id': 'x', 'title': '标题很长' * 20, 'extractor_key': 'BiliBili', 'webpage_url': 'https://www.bilibili.com/video/BV1xx411c7mD',
         'uploader': '作者', 'duration': 4212, 'comment_count': 243000, 'thumbnail': 'https://a/cover.png',
         'subtitles': {'danmaku': _SUB, 'zh-Hans': _SUB, 'en': _SUB}, 'language': 'en',
         'formats': [_format(h) for h in (360, 480, 720, 1080)]}
PICTURES = [{'url': f'https://a/{i}.jpg', 'urls': [f'https://a/{i}.jpg'], 'thumb': f'https://a/t{i}.jpg', 'ext': 'jpg',
             'width': 1080, 'height': 1440} for i in range(17)]
INFOS = {           # https://example.com/<名字> 解析出来的样子
    'video': VIDEO,
    'gallery': {**VIDEO, 'id': 'g', 'extractor_key': 'TwitterPhoto', 'webpage_url': 'https://x.com/a/status/1', 'formats': [],
                'vd_gallery': PICTURES, 'subtitles': {}},
    'page': {**VIDEO, 'id': 'p', 'extractor_key': 'Generic', 'extractor': 'generic', 'webpage_url': 'https://abc.com/v/1',
             'comment_count': None, 'subtitles': {}},
    'live': {**VIDEO, 'id': 'l', 'is_live': True, 'live_status': 'is_live', 'duration': None, 'subtitles': {}},
}
SNIFFED = {}            # 'static' / 'dynamic'：在网页里找到哪些视频
MEDIA = {'dur': 60.0, 'rate': 5e6, 'vc': 'h264', 'ac': 'aac', 'w': 1920, 'h': 1080, 'fps': 30.0}       # 视频文件的参数


def resource(key, **k):
    """在网页里找到的一个视频"""
    return sniffer.Resource(**{'key': key, 'kind': 'hls', 'url': f'https://a/{key}.m3u8', 'label': '1080P',
                               'page_url': 'https://abc.com/v/1', 'page_title': '网页标题', **k})


def collection_info(sources=False, **k):
    """一个合集（选集窗口用的）；sources：主页、收藏夹那种有好几个列表的"""
    entries = [{'title': f'第 {i} 集', 'url': f'https://example.com/ep{i}', 'duration': 60 * i} for i in range(1, 9)]
    entries[5]['invalid'] = True
    col = {'kind': '合集', 'title': '合集名字', 'entries': entries, 'current': 1, 'platform': 'B站', 'uploader': '作者'}
    if sources:
        col.update(kind='主页', current=-1, source='a',
                   sources=[{'key': 'a', 'label': '投稿', 'count': 8}, {'key': 'b', 'label': '收藏', 'count': 2}])
    return {**col, **k}


# ------------------------------------------------------------ 假引擎
class EngineError(Exception):
    """引擎回的错（显示给用户看的那句话）"""


class FakeEngine:
    """假的网盘 / Telegram 引擎：界面发来的请求在这里回（do_方法名）。方法名、参数名和 Go 那边一样，界面写错了会记成毛病
    （界面和 Go 的方法名对不对得上，另外由 test_consistency.py 拿真的 Go 代码比）。"""
    USER = {'name': '小明', 'username': 'xiaoming', 'phone': '', 'premium': False}
    _last = 0

    def __init__(self):
        self.reset()

    def reset(self):
        self.calls = []             # 收到过的 (方法, 参数)
        self.fails = {}             # 方法名 → 回什么错
        self.locked = False         # 分享要不要提取码
        self.qr = 'waiting'         # 网盘扫码的状态
        self.captchas = []
        self.known = {}             # 任务 id → 任务
        self.status = {'loggedIn': True, 'hasApi': True, 'builtinApi': True, 'customApi': False, 'apiId': 0, 'user': self.USER}

    def start(self, eng):
        eng._message.emit({'event': 'ready', 'data': {'version': 'test', 'settings': {
            'maxConcurrent': 3, 'connsPerTask': 8, 'speedLimitKB': 0, 'maxAutoRetries': 3, 'proxy': ''}}})

    def event(self, name, data):
        """引擎主动发来一条消息"""
        WIN.pan._message.emit({'event': name, 'data': json.loads(json.dumps(data))})
        spin()

    def answer(self, eng, msg):
        msg = json.loads(json.dumps(msg))           # 真的走一遍 JSON：带了传不过去的东西在这里露馅
        rid, method, params = msg['id'], msg['method'], msg.get('params') or {}
        if not rid:                                  # id=0 是取消，不用回
            return True
        self.calls.append((method, params))
        reply = {'id': rid}
        try:
            if method in self.fails:
                raise EngineError(self.fails[method])
            reply['result'] = json.loads(json.dumps(getattr(self, 'do_' + method)(**params)))
        except EngineError as e:
            reply['error'] = str(e)
        except (AttributeError, TypeError) as e:
            trouble('引擎不认识', f'{method} {params}：{e}\n  {_who()}')
            reply['error'] = str(e)
        waiter = eng._waiters.get(rid)
        if waiter:                                   # call_sync：正在界面线程里等着
            waiter[1].update(reply)
            waiter[0].set()
        else:
            QTimer.singleShot(0, lambda: eng._message.emit(reply))      # 真的引擎也是过一会儿才回
        return True

    # -------- 网盘：分享和任务
    def task(self, name='第1集.mp4', status='running', **k):
        FakeEngine._last += 1
        t = {'id': f't{self._last}', 'name': name, 'status': status, 'size': 50 << 20, 'downloaded': 10 << 20, 'speed': 1 << 20,
             'eta': 40, 'phase': '', 'error': '', 'needLogin': False, 'filePath': '', 'saveDir': SAVE, 'provider': 'quark', **k}
        self.known[t['id']] = t
        return t

    def _set(self, ids, status):
        got = [self.known[i] for i in ids if i in self.known]
        for t in got:
            t['status'] = status
        WIN.pan._message.emit({'event': 'tasks', 'data': {'updated': json.loads(json.dumps(got)), 'removed': []}})

    def do_listTasks(self):
        return list(self.known.values())

    def do_detect(self, text):
        return {'shares': [{'provider': 'quark', 'id': m, 'url': f'https://pan.quark.cn/s/{m}', 'pwd': ''}
                           for m in re.findall(r'pan\.quark\.cn/s/(\w+)', text)]}

    def do_openShare(self, link, pwd):
        if self.locked and pwd != 'abcd':
            return {'sessionId': '', 'title': '', 'entries': [], 'needPassword': True, 'passwordLabel': '提取码',
                    'wrongPassword': bool(pwd), 'downloadNote': ''}
        return {'sessionId': 's1', 'title': '分享的名字', 'needPassword': False, 'passwordLabel': '', 'wrongPassword': False,
                'downloadNote': '', 'entries': self.do_listDir('s1', '')}

    def do_listDir(self, sessionId, dirId):
        pre = f'{dirId}/' if dirId else ''
        dirs = [{'id': 'd1', 'name': '文件夹', 'isDir': True, 'size': 0}, {'id': 'd2', 'name': '又一个', 'isDir': True, 'size': 0}]
        return ([] if dirId else dirs) + [{'id': f'{pre}f{i}', 'name': f'{pre}第{i}集.mp4', 'isDir': False, 'size': i * (100 << 20)}
                                          for i in range(1, 4)]

    def do_listTree(self, sessionId, ids):
        return {'dirs': {i: self.do_listDir(sessionId, i) for i in ids}, 'truncated': False, 'failed': 0}

    def do_stageNote(self, sessionId, sizes, folders):
        return {'text': '会先转存到你的网盘', 'warn': False, 'login': False}

    def do_addShareTasks(self, sessionId, entries, saveDir, repeatBatch=''):
        return {'added': [self.task(f'第{i + 1}集.mp4', saveDir=saveDir) for i in range(3)], 'errors': []}

    def do_closeShare(self, sessionId):
        pass

    def do_downloadNote(self, sessionId):
        return ''

    def do_pauseMany(self, ids):
        self._set(ids, 'paused')

    def do_resumeMany(self, ids):
        self._set(ids, 'running')

    def do_resume(self, id):        # noqa: A002 - 参数名和引擎一样
        self._set([id], 'running')

    def do_pauseAll(self):
        self._set(list(self.known), 'paused')

    def do_resumeAll(self):
        self._set(list(self.known), 'running')

    def do_removeMany(self, ids, deleteFile):
        for i in ids:
            self.known.pop(i, None)
        WIN.pan._message.emit({'event': 'tasks', 'data': {'updated': [], 'removed': ids}})

    def do_saveSettings(self, settings):
        return settings

    # -------- 网盘：账号和验证码
    def account(self, provider, on=True):
        return {'provider': provider, 'loggedIn': on, 'nickname': '小明' if on else '', 'vip': 'SVIP' if on else '', 'expiresAt': 0,
                'expired': False, 'checked': True, 'note': ''}

    def do_accounts(self):
        return [self.account(p, i % 2 == 0) for i, p in enumerate(pan.LOGIN_PROVIDERS)]

    def do_refreshAccount(self, provider, force):
        return self.account(provider)

    def do_logout(self, provider):
        pass

    def do_loginToken(self, provider, token):
        return self.account(provider)

    def do_startQR(self, provider):
        return {'id': 'q1', 'hint': '用手机 App 扫码', 'image': data_uri(64, 64), 'link': 'https://a/login' if provider == 'pikpak' else ''}

    def do_pollQR(self, provider, qrId):
        return {'state': self.qr, 'message': '', 'account': self.account(provider) if self.qr == 'confirmed' else None}

    @staticmethod
    def captcha(cid='c1'):
        return {'id': cid, 'provider': 'baidu', 'prompt': '请输入图里的字', 'image': data_uri(120, 40)}

    def do_pendingCaptchas(self):
        return self.captchas

    def do_refreshCaptcha(self, id):        # noqa: A002
        return self.captcha(id)

    def do_submitCaptcha(self, id, code):       # noqa: A002
        self.captchas = []

    def do_cancelCaptcha(self, id):     # noqa: A002
        self.captchas = []

    # -------- Telegram
    def do_tgConfig(self, proxy):
        pass

    def do_tgStatus(self):
        return self.status

    def do_tgDetect(self, text):
        return [{'url': f'https://t.me/{m}', 'username': m} for m in re.findall(r't\.me/(\w+)', text)]

    def do_tgOpen(self, url):
        return {'sessionId': 'tg1', 'title': '频道名字', 'url': url, 'kind': 'channel', 'username': 'some_channel', 'members': 12000,
                'about': '频道介绍', 'avatar': data_uri(40, 40), 'counts': {'video': 40, 'audio': 3, 'file': 5}, 'postItems': [],
                'postError': '', 'note': '', 'peerId': 1}

    def do_tgClose(self, sessionId):
        pass

    def do_tgScan(self, sessionId, kind, limit):
        n = 8 if kind == 'video' else 3
        items = [{'id': f'{kind}{i}', 'name': f'{kind}_{i}.mp4', 'title': f'说明 {i}', 'caption': f'说明 {i}', 'size': i << 20, 'kind': kind,
                  'msgId': i, 'thumb': data_uri(32, 18) if i < 3 else ''} for i in range(1, n + 1)]
        return {'items': items, 'loaded': n, 'total': 40 if kind == 'video' else n, 'done': kind != 'video'}

    def do_tgDownload(self, sessionId, ids, saveDir, repeatBatch=''):
        return {'added': [self.task(f'{i}.mp4', provider='telegram', saveDir=saveDir) for i in ids], 'errors': []}

    def do_tgLoginQR(self):
        return {'stage': 'qr', 'qrSeq': 1, 'qrImage': data_uri(64, 64), 'expiresIn': 30}

    do_tgLoginState = do_tgLoginQR

    def do_tgSendCode(self, phone):
        return {'stage': 'code', 'codeVia': 'app', 'codeLen': 5, 'nextVia': 'sms'}

    def do_tgResendCode(self):
        return {'stage': 'code', 'codeVia': 'sms', 'codeLen': 5, 'nextVia': ''}

    def do_tgSignIn(self, code):
        return {'stage': 'password', 'hint': '提示'}

    def do_tgPassword(self, password):
        return {'stage': 'done', 'user': self.USER}

    def do_tgSetApi(self, apiId, apiHash):
        return self.status

    def do_tgCancelLogin(self):
        pass

    def do_tgLogout(self):
        pass

    def do_tgDialogs(self):
        return [{'kind': k, 'title': f'对话 {i}', 'url': f'https://t.me/chan{i}', 'username': f'chan{i}', 'members': 100,
                 'avatar': data_uri(40, 40) if i else ''} for i, k in enumerate(('saved', 'channel', 'group', 'bot', 'channel'))]


# ------------------------------------------------------------ 转事件、看样子
def spin(until=None, limit=20.0, least=2, why=''):
    """让界面转一会儿：定时器、后台线程发回来的信号、要删的控件都走一遍。until：等到它成立为止；least：至少转几圈（一圈约 4 毫秒）"""
    end, n = time.monotonic() + limit, 0
    while True:
        APP.processEvents()
        APP.sendPostedEvents(None, QEvent.DeferredDelete)
        n += 1
        if n >= least and (until is None or until()):
            if until is not None:
                APP.processEvents()         # 刚加进来的按钮，下一圈才显示出来
            return
        if until is not None and time.monotonic() > end:
            raise AssertionError(f'等了 {limit:g} 秒还没好：{why}')
        time.sleep(0.004)


def in_loop(how):
    """和真的运行时一样，在一个转着的事件循环里做 how()：要删的控件（deleteLater）等它做完才删。
    不这样的话，点一下会重画自己、又弹窗的按钮，弹窗一开按钮就没了，整个程序崩掉——真的用的时候不会"""
    loop, done, errors = QEventLoop(), [], []

    def work():
        try:
            how()
        except BaseException as e:  # noqa: BLE001 - 在 Qt 的槽里抛出去会被吞掉：先存着
            errors.append(e)
        done.append(1)
        loop.quit()
    QTimer.singleShot(0, work)
    while not done:
        loop.exec()
    if errors:
        raise errors[0]


_IDLE = threading.Condition.wait.__code__, thread_pool._worker.__code__         # 线程停在这两处：在等，手上没有活


def _working():
    """手上还有活的后台线程（打开浏览器、查登录、找新版、下封面……）。停着等的不算：线程池里闲着的，扫码登录隔一会儿才问一次的"""
    at = sys._current_frames()
    return [t.name for t in threading.enumerate() if t is not threading.main_thread() and t.ident in at and at[t.ident].f_code not in _IDLE]


def settle():
    """等后台的活忙完：查历史库的那条线程（侧边栏、历史记录页、搜索是后台查好再画的），和软件临时开的线程"""
    for _ in range(2):
        spin()
        WIN._io.submit(lambda: None).result(20)
        spin(lambda: not _working(), why=f'后台线程还没做完：{_working()}')


_shots = []


def look(w, name='', now=False):
    """真的画一遍：paintEvent 里的错这时候才会出来。看得见的字记进 WORDS。now：看的就是后台还没做完时的样子（正在下载……），不等"""
    if not now:
        settle()                # 等后台查好的画上去，不然慢的电脑上看见的是空的、或者上一页的
    if w is WIN:
        WIN._refresh_status()   # 「下载中 N · 等待 N」那一行 0.6 秒才刷新一次，不等它
    pm = w.grab()
    if pm.isNull():
        raise AssertionError(f'{w} 画不出来')
    WORDS.update(dict.fromkeys((type(w).__name__, *x) for x in words(w)))
    for x in loose(w):
        trouble('没接线', f'{type(w).__name__} 上的{x}：动了没反应')
    if SHOTS:
        _shots.append(name or type(w).__name__)
        os.makedirs(SHOTS, exist_ok=True)
        pm.save(os.path.join(SHOTS, f'{len(_shots):03d}-{_shots[-1]}.png'))


def _plain(text):
    """每次不一样的去掉：数字写成 N，路径写成 <路径>，几分钟前都算「刚刚」；太长的只留前面"""
    text = re.sub(r'<[^>]+>', '', text)
    # TEMP 可能有空格。只有本次测试的目录前缀可以跨空格，路径后面的操作文字仍须核对。
    if ' ' in BOX and ':' in text:
        # 详情页在斜杠、下划线、长单词等位置加断行机会，评论窗口会从中间缩短路径。
        if '…' in text:
            def restore(match):
                prefix = match[1].replace('/', '\\').casefold()
                root = BOX.replace('/', '\\').casefold()
                if root.startswith(prefix):
                    # 省略号后也可能有空格。只补回两端都能对上测试目录的缺口。
                    tail = match.string[match.end():].replace('/', '\\').casefold()
                    for start in range(len(prefix) + 1, len(root)):
                        if tail.startswith(root[start:]):
                            return BOX[:start]
                return match.group()
            text = re.sub(r'\b([A-Za-z]:[\\/][^…\r\n]*?)…', restore, text)
        box = r'\u200b?'.join(r'[\\/]' if ch in '\\/' else re.escape(ch) for ch in BOX) + r'\u200b?'
        stop = r'\s，。；：！？、（）'
        text = re.sub(box + rf'(?:[\\/][^{stop}]*)?(?=$|[{stop}])', '<路径>', text, flags=re.I)
    text = re.sub(r'\b[A-Za-z]:[\\/]\S*', '<路径>', text)
    text = re.sub(r'\d+ (分钟|小时)前|昨天 \d+:\d+', '刚刚', text)
    text = ' '.join(re.sub(r'\d+', 'N', text).split())
    return text[:60] + '…' * (len(text) > 60)


def words(w):
    """w 里面看得见的字：[(按钮 / 菜单 / 文字 / 下拉 / 输入, 字)]，灰着的注明。
    一张卡片、一个弹窗上的按钮合成一条，一个菜单合成一条：哪种状态下少了哪个、先后换了，都看得出来"""
    def say(x):
        text = _plain(x.text() or x.toolTip())
        return text and text + ' [灰]' * (not x.isEnabled())
    if isinstance(w, QMenu):
        return [('菜单', ' ¦ '.join(filter(None, map(say, w.actions()))))]
    seen = [x for x in w.findChildren(QWidget) if x.isVisible()]
    push = [t for x in seen if isinstance(x, QAbstractButton) and (t := say(x))]
    out = [('按钮', t) for t in (push if w is WIN else [' ¦ '.join(push)])]         # 主窗口里什么都有，合成一条太长，一个一个记
    out += [('文字', _plain(x.text())) for x in seen if isinstance(x, QLabel)]
    out += [('下拉', ' ¦ '.join(_plain(x.itemText(i)) for i in range(x.count()))) for x in seen if isinstance(x, QComboBox)]
    out += [('输入', _plain(x.placeholderText())) for x in seen if isinstance(x, QLineEdit)]
    return [x for x in out if x[1]]


def listed():
    """名单：{哪个测试: {看得见的}}。一样东西只写在第一个看见它的测试下面"""
    out, now = {}, None
    with contextlib.suppress(FileNotFoundError), open(LIST, encoding='utf-8') as f:
        for line in f.read().splitlines():
            if line.startswith('['):
                now = out.setdefault(line[1:-1], set())
            elif line and not line.startswith('#'):
                now.add(tuple(line.split('\t')))
    return out


def same_as_list(test):
    """这一条测试里看得见的，和名单上的一样不一样"""
    if SAVE_LIST:
        _new[test] = [x for x in WORDS if not any(x in had for had in _new.values())]
        return
    want = listed()
    gone = [x for x in sorted(want.get(test, ())) if x not in WORDS]
    more = [x for x in WORDS if not any(x in had for had in want.values())]
    if gone or more:
        raise AssertionError('看得见的东西和 tools/gui_items.txt 不一样（界面真的改了的话，怎么重新写见 guikit.py 开头）：'
                             + ''.join(f'\n  少了  {"  ".join(x)}' for x in gone) + ''.join(f'\n  多了  {"  ".join(x)}' for x in more))


_new = {}


def save_list():
    with open(LIST, 'w', encoding='utf-8', newline='\n') as f:
        f.write('# test_gui_smoke.py 的每个测试里应当看得见哪些字，是它自己写的，不要手改。怎么来的、怎么重新写，见 guikit.py 开头。\n'
                '# 一样东西只写在第一个看见它的测试下面。N 是数字。\n')
        for test, items in _new.items():
            if items:
                f.write(f'\n[{test}]\n' + ''.join('\t'.join(x) + '\n' for x in sorted(items)))


def shown(w):
    return shiboken6.isValid(w) and w.isVisible()


def cls_name(cls):
    return f'{cls.__module__.rsplit(".", 1)[-1]}.{cls.__name__}'


# ------------------------------------------------------------ 弹窗
def dialogs():
    """现在看得见的弹窗：单独一个窗口的（QDialog），和盖在窗口里面的（ui.Overlay）"""
    tops = [w for w in APP.topLevelWidgets() if w.isVisible()]
    return [w for w in tops if isinstance(w, QDialog)] + [o for w in tops for o in w.findChildren(ui.Overlay) if o.isVisible()]


def title_of(d):
    t = getattr(d, 'title', None)
    return (t.text() if hasattr(t, 'text') else '') or d.windowTitle()


def shut(d):
    """按 Esc 关掉（每个弹窗都应当能这样关）"""
    if not shown(d):
        return
    QTest.keyClick(d, Qt.Key_Escape)
    with contextlib.suppress(AssertionError):
        spin(lambda: not shown(d), limit=3)
    if shown(d):
        d.reject() if isinstance(d, QDialog) else d.close_panel()
        raise AssertionError(f'{cls_name(type(d))} 按 Esc 关不掉')


class _Step:
    """一次 step()：等着哪些弹窗、见过哪些"""
    stack = []

    def __init__(self, plan, loose):
        self.plan = [p if isinstance(p, tuple) else (p, None) for p in plan]
        self.loose, self.known, self.errors = loose, dialogs(), []
        self.busy = self.asked = False

    def tick(self):
        if self.stack[-1] is not self or self.busy:         # 弹窗里又开了弹窗：归里面那一步管
            return
        d = next((x for x in dialogs() if not any(x is k for k in self.known)), None)
        if d is None:
            return
        self.known.append(d)
        self.busy = True
        try:
            self.meet(d)
        except BaseException as e:  # noqa: BLE001 - 在 Qt 的槽里抛出去会被吞掉：先存着，step() 最后再抛
            self.errors.append(e)
        finally:
            self.busy = False

    def meet(self, d):
        name, act = cls_name(type(d)), None
        SEEN.add(name)
        if self.plan:
            want, act = self.plan.pop(0)
            if type(d) is not want:
                self.errors.append(AssertionError(f'应当弹出 {want.__name__}，弹出来的是 {name}「{title_of(d)}」'))
                act = None
        elif not self.loose:
            self.errors.append(AssertionError(f'多弹了一个 {name}「{title_of(d)}」'))
        elif type(d) is ui.Dialog:
            self.asked = True
            act = agree if self.loose == 'yes' else None
        try:
            spin()
            look(d, name)
            if act:
                act(d)
                spin()
        finally:
            shut(d)


def agree(d):
    """问「确定吗」的对话框：点确定"""
    if d._default is not None:
        d._default.click()


def step(how, *plan, loose=False, wait=0.0):
    """做一件事。这中间应当依次弹出 plan 里的弹窗（写「类」，或者「(类, 在里面做什么)」）：每个都画一遍、做里面的动作、按 Esc 关掉。
    没料到的弹窗算毛病。loose=True：弹什么都行，关掉就好；loose='yes'：问「确定吗」的就点确定。
    wait：再多等几秒，看有没有后弹出来的。返回的 .asked = 问过「确定吗」"""
    st = _Step(plan, loose)
    st.stack.append(st)
    timer = QTimer()            # how() 里面多半就停在弹窗的 exec() 上了：靠它去看、去关
    timer.timeout.connect(st.tick)
    timer.start(15)
    try:
        in_loop(how)
        spin(lambda: st.tick() or not st.plan or st.errors, why=f'应当弹出 {[p[0].__name__ for p in st.plan]}')
        quiet = time.monotonic() + wait
        while not st.errors:
            met = len(st.known)
            spin()
            st.tick()
            if len(st.known) == met and time.monotonic() >= quiet:
                break
    finally:
        timer.stop()
        st.stack.pop()
    if st.errors:
        raise st.errors[0]
    return st


# ------------------------------------------------------------ 菜单
MENU = types.SimpleNamespace(pick=None, items=[], opened=0, done=None)      # pick：下次打开菜单时点第几项；done：点过的是哪一项


def _menu_items(m):
    for a in m.actions():
        if a.menu() is not None:
            yield from _menu_items(a.menu())
        elif not a.isSeparator():
            yield a


def _test_menu(m):
    m.exec = lambda *_pos: _menu_exec(m)
    return m


def _menu_exec(m):
    """代替 QMenu.exec：弹出来画一遍，收起来，再点 MENU.pick 那一项（和真的一样，先收起来再触发）"""
    MENU.opened += 1
    m.popup(QPoint(20, 20))
    spin()
    look(m, 'menu')
    for a in m.actions():
        if a.menu() is not None:
            look(a.menu(), 'submenu')
    acts = list(_menu_items(m))
    MENU.items = [a.text() for a in acts]
    for a in acts:
        must_work(a)
    pick, MENU.pick = MENU.pick, None
    chosen = acts[pick] if pick is not None and pick < len(acts) else None
    m.hide()
    if chosen is not None:
        MENU.done = MENU.items[pick]
        if chosen.isEnabled():
            chosen.trigger()
    return chosen


def menu(how, skip=(), wait=0.0):
    """打开一个菜单，把每一项都点一遍，返回有哪些项。每点一项都重新打开：how 里要重新造数据，上一项可能把东西删了。
    点了会问「确定吗」的，取消、确定各来一遍"""
    before = MENU.opened
    step(how, loose=True)
    if MENU.opened != before + 1 or not MENU.items:
        raise AssertionError('菜单没有打开')
    names = list(MENU.items)
    clean('打开菜单')
    for i, name in enumerate(names):
        if name in skip:
            continue
        for answer in (True, 'yes'):
            MENU.pick, MENU.done = i, None
            st = step(how, loose=answer, wait=wait)
            if MENU.done != name:
                raise AssertionError(f'菜单里的「{name}」没点到，点到的是 {MENU.done}')
            settle()
            clean(f'菜单里的「{name}」')
            if not st.asked:
                break
    return names


# ------------------------------------------------------------ 有没有接线
# 不接线也对的：在哪个窗口里的什么（填好、勾好以后，按「确定」才去读）
READ_LATER = {('CommentDialog', '保存头像'), ('EpisodeDialog', '解析完自动下载'), ('SectionDialog', '精确剪切'), ('SectionDialog', 'Combo'),
              ('TextDialog', 'QLineEdit'), ('TgLoginDialog', 'QLineEdit')}
# 软件自己写的信号，有的地方用不着
SPARE = {'CoverView.clicked', '_Row.menu', 'Engine.list_progress', 'GalleryImages.loaded', 'LibraryCovers.ready', '_CloudSignals.login_done',
         'GalleryPicker.closed', 'ImagePreview.closed', 'SearchPanel.closed', 'SettingsPanel.closed'}
_NOT_USE = {'destroyed', 'objectNameChanged', 'windowTitleChanged', 'windowIconChanged', 'windowIconTextChanged', 'customContextMenuRequested'}


def _wires(x):
    """这个东西的每个信号接了几根线：{信号名: 几根}。改名、删掉这类和「动了有没有反应」无关的不看"""
    mo, out = x.metaObject(), {}
    for m in map(mo.method, range(mo.methodCount())):
        name = m.name().data().decode()
        if m.methodType() == QMetaMethod.MethodType.Signal and name not in _NOT_USE:
            out[name] = out.get(name, 0) + x.receivers(SIGNAL(m.methodSignature().data().decode()))
    return out


@functools.cache
def _born_with(kind, button=False):
    """一个谁都没接过的 kind，身上已经有几根线"""
    x = kind()
    if button:
        x.setClearButtonEnabled(True)
    return sum(_wires(x).values())


def _self_wires(x):
    """控件自己给自己接的线，不算：开关拨一下要播放滑动的动画；输入框里带着「×」「放大镜」的，有字没字样子不一样"""
    if isinstance(x, ui.Toggle):
        return _born_with(ui.Toggle)
    return _born_with(QLineEdit, True) if isinstance(x, QLineEdit) and x.actions() else 0


def _above(x):
    while x:
        yield type(x).__name__
        x = x.parent()


def loose(w):
    """w 上能动、但一根线都没接的（软件不报错，只是动了没反应）：看得见、没灰的按钮、开关、下拉框、数字框、输入框，
    定时器，还有软件自己写的信号"""
    inputs = (QAbstractButton, QComboBox, QAbstractSpinBox, QAbstractSlider, QLineEdit, QPlainTextEdit, QTextEdit)
    for x in w.findChildren(QWidget):
        if not isinstance(x, inputs) or not x.isVisible() or not x.isEnabled() or isinstance(x.parent(), (QComboBox, QAbstractSpinBox, QLineEdit)):
            continue
        what = isinstance(x, QAbstractButton) and _plain(x.text() or x.toolTip()) or type(x).__name__
        if getattr(x, 'isReadOnly', bool)() or sum(_wires(x).values()) > _self_wires(x):
            continue
        if not any((where, part) in READ_LATER for where in _above(x) for _w, part in READ_LATER if what.startswith(part)):
            yield f'「{what}」'
    for t in w.findChildren(QTimer):
        if not _wires(t)['timeout']:
            yield f'定时器（{type(t.parent()).__name__}，{t.interval()} 毫秒）'
    things = [w, *w.findChildren(QObject)]
    things += [v for x in things if type(x).__module__.startswith('app.') for v in vars(x).values() if isinstance(v, QObject)]
    for x in {id(x): x for x in things}.values():
        own = {n for k in type(x).__mro__ if k.__module__.startswith('app.') for n, v in vars(k).items() if isinstance(v, Signal)}
        with contextlib.suppress(RuntimeError):         # 界面已经删掉、只剩个名字的
            for name, n in _wires(x).items() if own else ():
                if name in own and not n and f'{type(x).__name__}.{name}' not in SPARE:
                    yield f'信号 {type(x).__name__}.{name}'


# ------------------------------------------------------------ 点按钮
_MOUSE = ('mousePressEvent', 'mouseReleaseEvent', 'mouseDoubleClickEvent')
_SAYS = ('clicked(bool)', 'toggled(bool)', 'pressed()', 'released()', 'triggered(bool)')


def must_work(x):
    """按钮、菜单项：能点，却什么都没接（点了没反应），算毛病"""
    own = _self_wires(x) if isinstance(x, QAbstractButton) else sum(isinstance(w, QMenu) for w in x.associatedObjects())       # 菜单自己也接了一下
    if x.isEnabled() and sum(x.receivers(SIGNAL(s)) for s in _SAYS) <= own:
        trouble('点了没反应', f'「{x.text() or x.toolTip() or type(x).__name__}」什么都没接')


def _own(w, names):
    """这个控件的类（软件自己写的）有没有实现这些鼠标事件"""
    return [n for n in names if any(n in vars(k) for k in type(w).__mro__ if k.__module__.startswith('app.'))]


def buttons(root):
    return [b for b in root.findChildren(QAbstractButton) if b.isVisible() and b.isEnabled()]


def clickable(root):
    """里面看得见、能点的：按钮、开关，还有软件自己写的能点的控件"""
    return [w for w in (root, *root.findChildren(QWidget)) if w.isVisible() and w.isEnabled() and
            (isinstance(w, QAbstractButton) or _own(w, _MOUSE) and not isinstance(w, ui.Overlay))]


def _middle(w):
    at = w.rect().center()
    return QPointF(at), QPointF(w.mapToGlobal(at))


def hover(w):
    """鼠标移到 w 上，动一下"""
    at, to = _middle(w)
    w.setAttribute(Qt.WA_UnderMouse, True)
    for e in (QEnterEvent(at, at, to), QMouseEvent(QEvent.MouseMove, at, to, Qt.NoButton, Qt.NoButton, Qt.NoModifier)):
        if shown(w):
            APP.sendEvent(w, e)


def wheel(w, dy=-120, pixels=0):
    """在 w 上滚一下滚轮。pixels：触控板那种一点一点的"""
    at, to = _middle(w)
    APP.sendEvent(w, QWheelEvent(at, to, QPoint(0, pixels), QPoint(0, dy), Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False))


def leave(w):
    if shown(w):
        w.setAttribute(Qt.WA_UnderMouse, False)
        APP.sendEvent(w, QEvent(QEvent.Leave))


def drag(w, dx, dy=0):
    """按住左键，从中间拖一段再松开"""
    at = QPointF(w.rect().center())
    to = at + QPointF(dx, dy)
    QTest.mousePress(w, Qt.LeftButton, pos=at.toPoint())
    APP.sendEvent(w, QMouseEvent(QEvent.MouseMove, to, QPointF(w.mapToGlobal(to)), Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
    QTest.mouseRelease(w, Qt.LeftButton, pos=to.toPoint())


def press(w):
    """点一下；能双击的再双击一下"""
    if isinstance(w, QAbstractButton):
        must_work(w)
        w.click()
    else:
        QTest.mouseClick(w, Qt.LeftButton)
    if shown(w) and _own(w, _MOUSE[2:]):
        QTest.mouseDClick(w, Qt.LeftButton)


def tap(b):
    """点这一个按钮。看不见、灰着，也算没过"""
    if not shown(b) or not b.isEnabled():
        raise AssertionError(f'「{b.text() or b.toolTip()}」点不了：{"灰着" if shown(b) else "看不见"}')
    press(b)


GONE = re.compile('移除|删除|清空|清除|重试|重新|取消|退出|再看一遍')       # 点了以后这一块可能就没了、重画了：留到最后点


def _next(root, done, skip):
    """下一个要点的：(哪个, 控件)；没有了是 (None, None)。按「第几个叫这个名字的」认，因为点一下界面可能就重画了"""
    last, count = (None, None), {}
    for w in clickable(root):
        name = (w.text() if isinstance(w, QAbstractButton) else '') or w.toolTip().split('\n')[0] or type(w).__name__
        count[name] = count.get(name, 0) + 1
        key = name, count[name]
        if key in done or any(re.search(x, name) for x in skip):
            continue
        if not GONE.search(name):
            return key, w
        if last[1] is None:
            last = key, w
    return last


def click_all(make, skip=(), wait=0.0):
    """make() 造出来的这一块（卡片、页面、弹窗）里，能点的都点一遍，鼠标先移上去。会问「确定吗」的，取消、确定各来一遍；开关点完再点回来。
    点了以后这一块没了、跳走了、按钮少了：再 make 一个接着点，直到新造出来的里面每个都点过（不然「移除」后面的就悄悄漏掉了）。
    skip：名字里有这些（正则）的不点"""
    done = set()
    while True:
        root, before = make(), len(done)
        while settle() or shown(root):          # 等画完再挑：刚重画过的话，旧的那些按钮还没删掉；后台还没画完的话，挑好的会被换掉
            key, w = _next(root, done, skip)
            if w is None:
                break
            done.add(key)
            if len(done) > 400:
                raise AssertionError(f'点不完：一直有新的按钮冒出来，最后一个是「{key[0]}」')
            hover(w)
            if shown(w):
                look(w, now=True)
                st = step(lambda: press(w), loose=True, wait=wait)
                clean(f'点「{key[0]}」')
                if st.asked and shown(w):
                    step(lambda: press(w), loose='yes', wait=wait)
                    clean(f'点「{key[0]}」再点确定')
                elif shown(w) and isinstance(w, QAbstractButton) and w.isCheckable():
                    step(w.click, loose=True)
                    clean(f'「{key[0]}」点回来')
            leave(w)
            if GONE.search(key[0]):
                break                   # 比如「重新解析」：电脑快的话这时已经解析好、换成另一张卡片了，慢的还没有。接着点就看运气了
        if len(done) == before:
            if not shown(root):
                raise AssertionError('要点的这一块看不见，里面的没法点')
            return


def each_item(combo):
    """下拉框打开看一眼，每一项都选一遍，再选回来"""
    if combo.isVisible() and combo.isEnabled():
        combo.showPopup()
        spin()
        combo.hidePopup()
    now = combo.currentIndex()
    for i in [*range(combo.count()), now]:
        combo.setCurrentIndex(i)
        spin()


# ------------------------------------------------------------ 造数据
def paste(*urls):
    """把链接贴进输入框，解析"""
    WIN.composer.edit.setPlainText('\n'.join(urls))
    WIN._parse_input()


def parse(*keys):
    """把 https://example.com/<名字> 贴进输入框解析，等都有了结果。返回对应的行（按 keys 的顺序；没有这一行的是 None）"""
    urls = [f'https://example.com/{k}' for k in keys]
    paste(*urls)
    parsed()
    rows = {r.url: r for r in WIN.rows.values()}
    return [rows.get(u) for u in urls]


def parsed():
    """等正在解析的都有了结果"""
    spin(lambda: not WIN._render_queue and not any(r.state == 'parsing' for r in WIN.rows.values()), why='解析完')
    settle()


def list_row():
    """一张「列表」卡片（粘贴的是主页、收藏夹）"""
    row, = parse('video')
    row.state, row.collection = 'list', collection_info(sources=True)
    WIN._render_result(row)
    spin()
    return row


def fail(row, act='', outdated=False, dead=False, site='x.com'):
    """把一张卡片变成「没解析成功」。act：下面给哪个按钮（explain 里的几种）"""
    row.state, row.error_raw, row.extra, row.outdated = 'error', 'ERROR: 原文', None, outdated
    row.why = explain.Why('没有解析成功', '为什么、怎么办', act, site, dead=dead)
    row.error = row.why.text
    WIN._render_result(row)
    spin()


def seed(more=0):
    """历史里放几条：下载过的视频（一个文件还在、一个不在了）、解析记录（视频、网盘各一条）、一个自己建的分区。more：再多放几条下载过的"""
    h = WIN.history
    path = saved_file()
    h.clear()
    h.clear_parses()
    old = types.SimpleNamespace()
    old.here = h.record(h.add_record('BiliBili:old', '旧视频', 'B站', '作者', 'https://example.com/video', '[1080P]', path, 1000,
                                     meta={'desc': '简介', 'duration': 60}))
    old.gone = h.record(h.add_record('BiliBili:gone', '文件不在了', 'YouTube', '', 'https://example.com/page', '[720P]',
                                     os.path.join(SAVE, '没有这个.mp4'), 1 << 30))
    for i in range(more):
        h.add_record(f'YouTube:{i}', f'视频 {i}', 'YouTube', '', 'https://example.com/video', '[1080P]', path, 1000)
    h.add_parse('video', 'p1', '解析过的视频', 'B站', '作者', 'https://example.com/video', '4 种画质')
    h.add_parse('pan', 'p2', '解析过的分享', '夸克网盘', '', 'https://pan.quark.cn/s/abc', '3 个文件', 3, 5 << 20)
    old.parses = {r['kind']: r for r in h.parses()}
    if not any(s['name'] == '自己的分区' for s in h.sections()):
        h.create_section('自己的分区', 'star', 'video')
    old.section = next(s for s in h.sections() if s['name'] == '自己的分区')
    h.move([old.here['id']], old.section['id'])
    WIN._after_history_change()
    settle()
    return old


def saved_file(name='旧视频.mp4', data=b'x' * 1000):
    """下载文件夹里的一个文件"""
    path = os.path.join(SAVE, name)
    with open(path, 'wb') as f:
        f.write(data)
    return path


def picture():
    return saved_file('图片.png', png(640, 480))


def download(status, vid='v1', live=False, **k):
    """下载页里放一个任务（不真的下），标题是「任务 <vid>」。k：任务上别的属性"""
    info = {'id': vid, 'subtitles': {}, 'extractor_key': 'BiliBili', 'is_live': live, 'webpage_url': VIDEO['webpage_url']}
    v = core.ParsedVideo(VIDEO['webpage_url'], info=info, title=f'任务 {vid}', platform='B站', duration=100, uploader='作者', options=[])
    t = core.DownloadTask(v, core.QualityOption('1080P', '1080P', 'x', 'video', size=50 << 20, streams=[('a', 0), ('b', 0)]), SAVE)
    t.status = status
    for name, value in k.items():
        if not hasattr(t, name):
            raise AssertionError(f'下载任务上没有 {name}')
        setattr(t, name, value)
    WIN.manager.tasks.append(t)
    WIN._on_task_updated(t)
    spin()
    return t


def task_states():
    """下载任务各种样子，一种一个：[(叫什么, 造一个)]"""
    path = saved_file()
    return [('下载中', lambda: download(core.RUNNING, progress=0.4, speed=3 << 20, eta=20, downloaded=20 << 20)),
            ('正在重试', lambda: download(core.RUNNING, retry='服务器没响应，正在重试（3/10）')),
            ('录直播', lambda: download(core.RUNNING, live=True, recorded=65.0)), ('排队', lambda: download(core.QUEUED)),
            ('暂停', lambda: download(core.PAUSED, progress=0.5)), ('合并', lambda: download(core.MERGING, stage='正在合并')),
            ('失败', lambda: download(core.FAILED, error='没有网络', error_raw='ERROR: xxx')), ('取消', lambda: download(core.CANCELED)),
            ('下好了（弹幕版）', lambda: download(core.DONE, filepath=path, hint='burned', note='服务器上缺了 2 片视频', burned_path=path)),
            ('下好了（有字幕）', lambda: download(core.DONE, filepath=path, hint='subs', extras=[path])),
            ('早就有了', lambda: download(core.EXISTS, filepath=path)),
            ('文件不见了', lambda: download(core.DONE, filepath=os.path.join(SAVE, '没有这个.mp4')))]


def pan_card(**engine):
    """一张打开好的网盘分享卡片。engine：假引擎的状态，比如 locked=True"""
    for name, value in engine.items():
        setattr(ENGINE, name, value)
    paste('https://pan.quark.cn/s/abc')
    spin(lambda: bool(WIN.pan_cards), why='网盘链接识别完成')
    card, = WIN.pan_cards.values()
    spin(lambda: card.state != 'opening', why='网盘分享打开')
    spin()
    return card


def pan_batch(status='running', **k):
    """下载页里的一批网盘文件"""
    added = [ENGINE.task(f'第{i}集.mp4', status, **k) for i in range(3)]
    WIN.pan_new_batch(None, 'quark', {'provider': 'quark', 'id': 'abc', 'url': 'https://pan.quark.cn/s/abc'}, '', '分享的名字', SAVE, added)
    ENGINE.event('tasks', {'updated': added, 'removed': []})
    return list(WIN.pan_batches.values())[-1]


def tg_card():
    """一张打开好的 Telegram 频道卡片"""
    paste('https://t.me/some_channel')
    spin(lambda: bool(WIN.tg_cards), why='Telegram链接识别完成')
    card, = WIN.tg_cards.values()
    spin(lambda: card.state != 'opening', why='频道打开')
    spin(least=10)
    return card


class FakeCloud:
    """连着谷歌云盘时的上传队列：每一组都是 state 这个状态"""

    def __init__(self, state):
        self.state, self.added, self.retried = state, [], []

    def group_state(self, _group):
        return self.state, 5, 10, 0, 1, '上传失败的原因'

    def uploaded_info(self, _path):
        return None

    def add_many(self, items, *a, **kw):
        batch = [(*item, *a) for item in items]
        self.added.extend(batch)
        return batch

    def flush(self):
        pass

    def checkpoint(self):
        return True

    def group_jobs(self, _group):
        return [{'id': 1, 'state': self.state}]

    def retry(self, jid):
        self.retried.append(jid)

    def wake(self):
        pass


@contextlib.contextmanager
def cloud_on(state):
    """假装已经连接了谷歌云盘，上传到了 state 这一步"""
    auth = types.SimpleNamespace(logged_in=True, email='a@example.com')
    auth.login, auth.logout = lambda: setattr(auth, 'logged_in', True), lambda: setattr(auth, 'logged_in', False)
    auth.set_email = lambda email: setattr(auth, 'email', email)
    WIN.cloud, WIN.cloud_drive = FakeCloud(state), types.SimpleNamespace(
        auth=auth, session=None, folder_link=lambda _path: 'https://a/folder', account=lambda: {'user': {'emailAddress': 'b@example.com'}})
    WIN._cloud_sync_chip()
    try:
        yield WIN.cloud
    finally:
        WIN.cloud = WIN.cloud_drive = None
        WIN._cloud_sync_chip()
        if WIN.settings_panel is not None and 'cloud' in WIN.settings_panel.pages:
            WIN.settings_panel._cloud_render()              # 软件里连上了就一直在，不会自己变没；这里变没了要跟着重画


# ------------------------------------------------------------ 搭台、收摊
_closed = []


def open_window():
    """开一个主窗口（和真的启动一样），等引擎准备好。已经有一个的话（测「退出再打开」）：旧的停掉，换成新的"""
    global WIN
    if WIN is not None:
        _closed.append(WIN)         # 留着不删：真的用的时候，退出以后整个进程就没了，不会有「窗口删了、程序还在跑」
        for t in WIN.findChildren(QTimer):
            t.stop()
    late, resume = [], gui.MainWindow._resume_retry
    with mock.patch.object(gui.MainWindow, '_resume_retry', lambda self: (resume(self), late.append(1))):
        WIN = gui.MainWindow()
    WIN.resize(1280, 860)
    WIN.show()
    spin(lambda: WIN.pan.alive and WIN.pan.tasks_loaded, why='引擎准备好')
    spin(lambda: late, why='读「重启以后要重新解析的链接」（启动后 0.7 秒）')         # 不等它，后面的测试写的会被它拿走
    spin(least=20)
    return WIN


def run_loop(how):
    """像真的运行时那样在 app.exec() 里做 how()，一直转到软件自己退出。平时不用它：退出以后弹窗的 exec() 会立刻返回"""
    failed = []

    def work():
        try:
            how()
        except BaseException as e:  # noqa: BLE001
            failed.append(e)
            APP.quit()
    late = QTimer(singleShot=True)
    late.timeout.connect(lambda: failed.append(AssertionError('软件没有退出')) or APP.quit())
    late.start(20000)
    QTimer.singleShot(0, work)
    APP.exec()
    late.stop()
    if failed:
        raise failed[0]


def start():
    """搭好台（一个进程只搭一次），返回主窗口"""
    global APP, ENGINE
    if APP is not None:
        return WIN
    faulthandler.enable()           # 崩了（不是报错）：打出停在哪里
    faulthandler.dump_traceback_later(int(os.environ.get('VD_HANG') or 900), exit=True)     # 卡死了（弹窗没人关）：打出停在哪里再退出
    ENGINE = FakeEngine()
    APP = gui.setup_app(sys.argv[:1])
    APP.setQuitOnLastWindowClosed(False)
    # 问系统信息，电脑忙的时候等不到回答，Python 会改成运行「ver」。换成什么都不运行：它会改用别的办法
    platform._syscmd_ver = lambda system='', release='', version='', *_a, **_k: (system, release, version)
    for obj, name, new in guard():
        mock.patch.object(obj, name, same_args(obj, name, new)).start()
    for mod in app_modules().values():
        for cls in vars(mod).values():
            if isinstance(cls, type) and cls.__module__ == mod.__name__ and 'paintEvent' in vars(cls):
                cls.paintEvent = _paint_safely(cls.paintEvent)
    mock.patch.dict(sys.modules, {'curl_cffi': None}).start()           # 装作没装：它自己连网，上面拦不住
    sys.excepthook = lambda *a: trouble('没接住的异常', _error_text(*a))
    threading.excepthook = lambda a: trouble('后台线程出错', _error_text(a.exc_type, a.exc_value, a.exc_traceback))
    sys.unraisablehook = lambda a: trouble('没接住的异常', _error_text(a.exc_type, a.exc_value, a.exc_traceback))
    logging.getLogger().addHandler(LogTrap(logging.WARNING))
    qInstallMessageHandler(_qt_message)
    open_window()
    _first.update(db=sqlite3.connect(':memory:', check_same_thread=False), settings=copy.deepcopy(vars(WIN.settings)), files=_files())
    WIN.history.conn.backup(_first['db'])
    return WIN


_first = {}             # 刚打开软件时的：历史库、设置、数据文件夹和下载文件夹里有哪些文件


def _files():
    return {os.path.join(folder, n) for folder, _dirs, names in os.walk(BOX) for n in names}


def blank():
    """数据也回到第一次打开软件的时候：历史、设置、登录、下载好的文件。每个测试前做一次，
    所以单独跑一条、换个先后、中间加一条，看见的都一样"""
    settle()
    with WIN.history._lock:
        _first['db'].backup(WIN.history.conn)
    for path in _files() - _first['files']:
        with contextlib.suppress(OSError):          # 还开着的（日志）删不掉，没关系
            os.remove(path)
    for h in WIN.findChildren(ui.SideHeader):       # 折叠起来的「视频分区」「最近下载」展开
        if not h.open:
            h.click()
    changed = [k for k, v in _first['settings'].items() if getattr(WIN.settings, k) != v]
    vars(WIN.settings).update(copy.deepcopy(_first['settings']))
    for k in changed:
        WIN.setting_changed(k)
    WIN.settings.save()
    WIN.cloud = WIN.cloud_drive = WIN.bili_account = WIN._app_rel = None
    WIN._core_new, WIN._bili_fails, WIN._clip_text, WIN._clip_urls = '', 0, '', []
    WIN._force_quit = WIN._really_quit = WIN._restart_pending = False
    for cache in (WIN.thumbs.pixmaps, WIN.thumbs.failed, WIN.gallery_images.thumbs, WIN.gallery_images.big, WIN.gallery_images.failed):
        cache.clear()           # 下过的封面、图片
    for name in ('settings_panel', 'search_panel'):         # 上面写着上次查更新、上次登录的结果：用到时重新造
        if getattr(WIN, name) is not None:
            getattr(WIN, name).deleteLater()
            setattr(WIN, name, None)
    for how in (WIN._hide_clip_bar, WIN.update_hint.hide, WIN._update_preset_btn, WIN._cloud_sync_chip, WIN._update_account,
                WIN._after_history_change):
        how()
    WIN._go('parse')
    settle()


def reset():
    """界面回到刚打开软件的样子：弹窗关掉，解析结果、任务清空，假的东西也都还原。数据不动（见 blank）"""
    for d in dialogs():
        shut(d)
    for x in (FILES, OPENED, SNIFFED, QGuiApplication.clipboard()):
        x.clear()
    BILI_QR[0] = 'waiting'
    WIN.settings.close_to_tray = False          # 前面的测试可能留下一个有托盘的窗口：点关闭只会缩进去，窗口就一直看不见了
    WIN.show()
    # 重置直接切换类别，不走正式界面的刷新入口，也要使上次遍历的后台读取失效。
    WIN._hist_gen += 1
    WIN.hist_mode, WIN.hist_kind, WIN.hist_section = 'parses', None, None
    WIN.settings.library_view = 'list'
    WIN.expanded_sections.clear()
    WIN._set_collapsed(False)
    WIN.notice.hide()
    WIN._clear_results()
    for t in list(WIN.manager.tasks):
        t.status = core.CANCELED
        WIN._remove_task(t)
    for b in list(WIN.pan_batches.values()):
        WIN.pan_clear_batch(b)
    ENGINE.do_removeMany(list(WIN.pan.tasks), False)
    spin()
    ENGINE.reset()
    WIN.pan.total_speed = WIN.manager._running = 0      # 假的下载线程什么都不干，也不归还「正在下几个」的名额


def main():
    """跑测试，跑完马上结束进程。不让 Python 自己慢慢收摊：那时控件被删的先后没准，有时会在 pyside6.abi3.dll 里崩掉，测试明明都过了却算没过。
    也不能用 os._exit：它还要让每个 DLL 收尾，十次有六次崩在那里"""
    r = unittest.main(exit=False).result
    code = 0 if r.wasSuccessful() and (r.testsRun or r.skipped) else 1
    if SAVE_LIST and not code:
        save_list()
    if APP is not None and sys.platform == 'win32':
        for w in (*_closed, WIN):
            w.history.conn.close()                  # 开着的文件删不掉
        shutil.rmtree(BOX, True)
        for f in (sys.stdout, sys.stderr):
            f.flush()
        ctypes.windll.kernel32.TerminateProcess(ctypes.c_void_p(-1), code)          # -1：自己
    sys.exit(code)


class Smoke(unittest.TestCase):
    """每个测试前回到刚打开软件的样子，做完看有没有冒出毛病"""

    @classmethod
    def setUpClass(cls):
        start()

    def setUp(self):
        MENU.pick = None
        reset()
        blank()
        clean('收拾上一条测试的时候')
        WORDS.clear()

    def tearDown(self):
        spin()
        clean('做完以后')
        if self._outcome.success:           # 没跑完的，看到的当然少
            same_as_list(self.id().split('.', 1)[1])
