import base64
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
from dataclasses import asdict, dataclass, field, fields

from . import secure_store, fsutil

_PRIVATE = ('proxy', 'yt_api_key')


# 各次写入虽然用独立临时文件，Windows 上并发替换同一目标仍可能互相拒绝。
_settings_lock = threading.Lock()


def _write_settings(data, locked=()):
    with _settings_lock:
        _store_settings(data, locked)


def _store_settings(data, locked):
    for key in _PRIVATE:
        value = data.get(key)
        slot = 'encrypted_' + key
        if value:
            if not secure_store.available():
                raise OSError('当前设备无法加密网络设置')
            blob = secure_store.protect(value.encode('utf-8'))
            data['extra'][slot] = base64.b64encode(blob).decode('ascii')
            data[key] = ''
        elif key not in locked:
            data['extra'].pop(slot, None)
    write_json(CONFIG_PATH, data, indent=2)


# 文件无法读取或原件没备份成功时，本次启动宁可不保存，也不能把唯一的原件覆盖掉。
_blocked = set()


def check_writable(path):
    if os.fspath(path) in _blocked:
        raise OSError('原文件无法读取或备份，未覆盖：' + os.fspath(path))


def write_json(path, data, **options):
    check_writable(path)
    fsutil.write_json(path, data, unique=True, ensure_ascii=False, **options)


def preserve_broken(path):
    path = os.fspath(path)
    try:
        with open(path, 'rb') as src, tempfile.NamedTemporaryFile(
                dir=os.path.dirname(path), prefix=os.path.basename(path) + '.broken-', delete=False) as dst:
            shutil.copyfileobj(src, dst)
        logging.getLogger(__name__).warning('文件有损坏，原件已另存：%s', dst.name)
    except OSError:
        _blocked.add(path)
        logging.getLogger(__name__).exception('保留原件失败，禁止覆盖：%s', path)


def read_json(path, kind):
    path = os.fspath(path)
    try:
        with open(path, encoding='utf-8') as f:
            obj = json.load(f)
        if isinstance(obj, kind):
            return obj
    except FileNotFoundError:
        return kind()
    except OSError:
        _blocked.add(path)
        logging.getLogger(__name__).exception('无法读取，禁止覆盖：%s', path)
        return kind()
    except (ValueError, RecursionError):
        pass
    preserve_broken(path)
    return kind()


def app_root():
    """程序所在目录：源码运行时为项目根目录，打包后为 exe 所在目录。只放程序文件（ffmpeg、网盘引擎等），不写数据。"""
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def data_root():
    """用户数据目录 %APPDATA%\\VideoDownloader：设置、下载历史、未完成的任务、网站登录信息、头像、日志、内核更新。
    装在 Program Files 里也能写；卸载 / 升级软件不会丢。B站登录和网盘账号本来就在这里。"""
    return os.path.join(os.environ.get('APPDATA') or os.path.expanduser('~'), 'VideoDownloader')


ROOT = app_root()
DATA = data_root()
CONFIG_PATH = os.path.join(DATA, 'config.json')
DEFAULT_DOWNLOAD_DIR = os.path.join(os.path.expanduser('~'), 'Downloads', '链接解析下载器')

# 2.1 之前这些数据放在程序文件夹里
LEGACY_ITEMS = ('config.json', 'history.db', 'history.db-wal', 'history.db-shm', 'tasks.json', 'cookies', 'avatar')


def has_legacy_data(folder):
    return any(os.path.isfile(os.path.join(folder, n)) for n in ('config.json', 'history.db'))


PENDING = os.path.join(DATA, 'import_pending')


def import_legacy(src, overwrite=True, dest=DATA):
    """把旧版程序文件夹里的数据复制到数据目录（原文件保留）。返回复制了哪些。"""
    os.makedirs(dest, exist_ok=True)
    done = []
    for name in LEGACY_ITEMS:
        s, d = os.path.join(src, name), os.path.join(dest, name)
        if not os.path.exists(s) or (os.path.exists(d) and not overwrite):
            continue
        if os.path.isdir(s):
            shutil.copytree(s, d, dirs_exist_ok=True)
        else:
            shutil.copy2(s, d)
        done.append(name)
    if 'history.db' in done:
        # 旧文件夹里没有 -wal / -shm 时，数据目录里残留的旧 -wal 会和新库对不上
        for ext in ('-wal', '-shm'):
            if not os.path.exists(os.path.join(src, 'history.db' + ext)):
                try:
                    os.remove(os.path.join(dest, 'history.db' + ext))
                except OSError:
                    pass
    return done


def _auto_migrate():
    """第一次用新版：数据目录里还没有设置和历史，就从旧版的程序文件夹搬过来（取最近用过的那份，原文件保留）。"""
    if has_legacy_data(DATA):
        return
    cands = [ROOT]
    if not getattr(sys, 'frozen', False):
        cands += [os.path.join(ROOT, 'dist', '链接解析下载器'), os.path.join(ROOT, 'dist', '视频解析下载器')]
    cands = [c for c in cands if has_legacy_data(c)]
    if not cands:
        return

    def mtime(c):
        return max((os.path.getmtime(os.path.join(c, n)) for n in ('history.db', 'config.json')
                    if os.path.isfile(os.path.join(c, n))), default=0)
    src = max(cands, key=mtime)
    import_legacy(src, overwrite=False)
    try:
        with open(os.path.join(DATA, 'migrated_from.txt'), 'w', encoding='utf-8') as f:
            f.write(src)
    except OSError:
        pass


def _apply_pending():
    """设置里「导入旧版数据」放进来的文件：启动时（还没打开数据库）换上。"""
    if not os.path.isdir(PENDING):
        return
    import_legacy(PENDING, overwrite=True)
    shutil.rmtree(PENDING, ignore_errors=True)


try:
    os.makedirs(DATA, exist_ok=True)
    _apply_pending()
    _auto_migrate()
except OSError:
    pass

FILENAME_TEMPLATES = {
    'title_quality': ('标题 [清晰度]', '%(title).80s [{quality}].%(ext)s'),
    'title': ('标题', '%(title).100s.%(ext)s'),
    'title_id': ('标题 [视频ID]', '%(title).80s [%(id)s].%(ext)s'),
    'uploader_title': ('作者 - 标题', '%(uploader).30s - %(title).80s.%(ext)s'),
}

CODEC_PREFERENCES = {
    'compat': '兼容优先（H.264，任何播放器都能放）',
    'quality': '体积优先（AV1/VP9/H.265，同画质文件更小）',
    'best': '画质优先（同一清晰度选码率最高的，文件最大）',
    'h264': '指定 H.264',           # 指定编码：这个清晰度有就选它，没有的按兼容优先选
    'h265': '指定 H.265',
    'av1': '指定 AV1',
    'vp9': '指定 VP9',
}

COOKIE_MODES = {
    'none': '不使用',
    'browser': '从浏览器读取',
    'file': 'cookies.txt 文件',
}

SUBFOLDER_MODES = {
    'none': '不分文件夹（全部放在下载目录）',
    'platform': '按平台（如 Download\\B站\\）',
    'platform_uploader': '按平台 + 作者（如 Download\\B站\\UP主名\\）',
}

SUB_LANG_MODES = {
    'zh_orig': '中文 + 原语言（推荐）',
    'zh': '只要中文（没有中文时用原语言）',
    'all': '全部人工字幕',
}

DANMAKU_AREAS = {          # 弹幕显示范围：画面高度的百分之几（和 B站 播放器的那几档一样）
    10: '最上面一小条（10%）',
    25: '1/4 屏',
    50: '半屏',
    75: '3/4 屏（默认）',
    100: '全屏',
}

BROWSERS = ['firefox', 'edge', 'chrome', 'brave', 'opera', 'vivaldi', 'chromium']


def recent_folders(paths):
    """只整理记录，不在启动和打开菜单时访问可能已断开的设备。"""
    unique = {}
    for path in paths:
        if not isinstance(path, str) or '\0' in path or not os.path.isabs(path):
            continue
        path = os.path.normpath(path)
        unique.setdefault(os.path.normcase(path), path)
        if len(unique) == 10:
            break
    return list(unique.values())


@dataclass
class Settings:
    download_dir: str = DEFAULT_DOWNLOAD_DIR
    max_concurrent: int = 3
    fragment_threads: int = 8     # 分片格式（HLS / DASH）同时下几片
    connections: int = 8          # 直链格式每个文件同时用几条连接（多连接下载，1 = 不用）
    filename_template: str = 'title_quality'
    codec_preference: str = 'compat'
    proxy: str = ''               # 空 = 跟随系统代理
    login_browser: str = ''       # 登录网站用哪个浏览器：空 = 自动（Edge 优先）/ Edge / Chrome / Brave（app/browser.py）
    cookie_mode: str = 'none'
    cookie_browser: str = 'firefox'
    cookie_file: str = ''
    auto_parse_clipboard: bool = True
    save_cover: bool = False      # 下载视频时同时保存封面
    embed_cover: bool = True      # 把封面写进视频/音频文件（资源管理器、播放器里显示封面）
    subfolder: str = 'none'       # 自动分文件夹
    notify_done: bool = True      # 下载完成时系统通知
    notify_sound: bool = True     # 全部下载完成时提示音
    open_dir_when_done: bool = False
    save_danmaku: bool = False    # 下 B站 视频时要不要弹幕。2.8 起默认不要（以前默认下成弹幕版，#32）；老用户存过的设置不变
    burn_danmaku: bool = True     # 另外生成弹幕画进视频的高帧率「弹幕版」，任何播放器都流畅
    danmaku_fps: int = 60
    danmaku_area: int = 75        # 弹幕显示范围（DANMAKU_AREAS）
    danmaku_4k_60: bool = True    # 4K 及以上的视频，弹幕版最高 60 帧（4K 120 帧软件编码极慢，很多设备硬件解码不了）
    keep_original: bool = False   # 生成弹幕版后是否保留原视频和外挂弹幕
    burn_hint_shown: bool = False  # 「下到的是弹幕版，不要弹幕在哪关」提醒过了（只提醒一次）
    close_to_tray: bool = True    # 关闭窗口时缩小到托盘，下载继续
    tray_hint_shown: bool = False
    tour_shown: bool = False      # 第一次打开时的新手引导看过了（设置 → 新手帮助 里能再看）
    hotkey: str = 'Ctrl+Alt+D'    # 全局快捷键：解析剪贴板里的链接
    check_core_update: bool = True
    auto_core_update: bool = True   # 有新内核时在后台直接下载，重启后生效
    core_channel: str = 'stable'    # 内核更新通道：stable 稳定版 / nightly 预览版
    show_hdr: bool = True           # 解析结果里列出 HDR / 杜比视界版本
    douyin_live: bool = True        # 抖音图文：在后台用浏览器打开帖子，找出实况图的动态部分（见 webpage.py）
    cloud_upload: bool = False      # 输入框下的「云盘」开关：下载完同时上传到谷歌云盘
    cloud_keep_local: bool = True   # 上传完保留本地文件（关掉则移到回收站）
    check_app_update: bool = True   # 启动时检查软件新版本（GitHub 发布页）
    skip_app_version: str = ''      # 用户选了「跳过这个版本」的版本号
    save_subs: bool = True        # 字幕（B站 CC / YouTube 等）
    sub_langs: str = 'zh_orig'
    embed_subs: bool = False      # 把字幕放进视频文件里（播放器的字幕菜单里开关），不另存 .srt
    sub_hint_shown: bool = False  # 「字幕怎么显示」提醒过了（只提醒一次）
    yt_api_key: str = ''          # YouTube Data API v3 密钥（可选，抓 YouTube 评论用官方接口）
    font_scale: int = 100         # 设置 → 字体：整体字号（%）
    side_font_scale: int = 100    # 侧边栏字号（在整体字号的基础上，%）
    font_latin: str = ''          # 英文用的字体（空 = 自带的 VDSans）
    font_cjk: str = ''            # 中文用的字体（空 = 微软雅黑）
    font_serif: str = ''          # 标题用的衬线字体（空 = 自带的 VDSerif）
    dark_oled: bool = False       # 深色时用纯黑（OLED）
    theme: str = 'system'         # 外观：system 跟随系统 / light / dark
    nickname: str = ''            # 首页问候语里的称呼
    show_tips: bool = True        # 显示功能说明（解释每个功能是做什么的小字）；关掉后界面更干净，状态和错误不受影响
    library_view: str = 'list'    # 「已下载的视频」怎么显示：list 列表 / grid 大封面
    sidebar_collapsed: bool = False
    preset: str = 'pick'          # 输入框下方的清晰度预设
    window_geometry: str = ''
    extra: dict = field(default_factory=dict)
    recent_dirs: list = field(default_factory=list)

    def __post_init__(self):
        self._locked = set()

    @classmethod
    def load(cls):
        data = read_json(CONFIG_PATH, dict)
        s = cls()
        choices = dict(filename_template=FILENAME_TEMPLATES, codec_preference=CODEC_PREFERENCES,
                       sub_langs=SUB_LANG_MODES, danmaku_area=DANMAKU_AREAS, subfolder=SUBFOLDER_MODES,
                       cookie_mode=COOKIE_MODES, core_channel=('stable', 'nightly'), theme=('system', 'light', 'dark'))
        broken = False
        for f in fields(cls):
            k = f.name
            if k not in data:
                continue
            v = data[k]
            if (type(v) is not f.type or (k in choices and v not in choices[k])
                    or (type(v) is int and abs(v) > 2**31 - 1) or (isinstance(v, str) and '\0' in v)):
                broken = True
                continue
            setattr(s, k, v)
        if broken:
            preserve_broken(CONFIG_PATH)
        s.recent_dirs = recent_folders(s.recent_dirs)
        if data and 'tour_shown' not in data:     # 从旧版升级的老用户：不弹新手引导
            s.tour_shown = True
        s.max_concurrent = min(max(int(s.max_concurrent or 3), 1), 10)
        old_extra = dict(s.extra) if any(getattr(s, name) for name in _PRIVATE) else None
        if data.get('fragment_threads') == 4 and not s.extra.get('frag8'):
            s.fragment_threads = 8      # 2.7.1 及以前默认 4：没改过的跟着新的默认走（服务器远、延迟高时快一倍多）
        s.extra['frag8'] = True
        migrate = False
        for key in _PRIVATE:
            if getattr(s, key):
                migrate = True
                continue
            encoded = s.extra.get('encrypted_' + key)
            if encoded:
                try:
                    blob = base64.b64decode(encoded, validate=True)
                    if not blob.startswith(secure_store.MAGIC):
                        raise ValueError
                    setattr(s, key, secure_store.unprotect(blob).decode('utf-8'))
                except (OSError, ValueError, TypeError):
                    s._locked.add(key)   # 当前用户解不开，保存别的设置也要保留原件
        if migrate and secure_store.available():
            try:
                # 只替换这两个值，其他旧字段保持原样。旧版保存设置也会保留 extra。
                out = dict(data, extra=old_extra)
                for key in _PRIVATE:
                    out[key] = getattr(s, key)
                _write_settings(out, s._locked)
            except OSError as e:
                logging.getLogger(__name__).warning('网络设置未能加密，保留原文件：%s', e)         # 以后用户自己改成 4 的不再动
        s.fragment_threads = min(max(int(s.fragment_threads or 8), 1), 16)
        s.connections = min(max(int(s.connections or 8), 1), 32)
        return s

    def save(self):
        data = asdict(self)
        _write_settings(data, self._locked)
        for key in _PRIVATE:
            if getattr(self, key):
                self._locked.discard(key)


def ffmpeg_dir():
    for d in (os.path.join(ROOT, 'ffmpeg'), os.path.join(getattr(sys, '_MEIPASS', ROOT), 'ffmpeg')):
        if os.path.isfile(os.path.join(d, 'ffmpeg.exe')):
            return d
    return None
