"""安卓端桥接层：复用电脑版的解析核心（app/core/ 等，打包时从电脑版源码同步过来）。

手机上随包的 FFmpeg 只会换封装（不能转码、不联网）：音视频分离的格式（B站、YouTube 高清）由这里分别下载视频流和音频流，
再交给 Kotlin 端合并成 MP4（见 Muxer.kt）。
"""
import json
import os
import re
import time

import parse_results as results
import bridge_formats as _part_formats
import bridge_parse as _part_parse
import bridge_download as _part_download
import bridge_clip as _part_clip
import bridge_extras as _part_extras
import bridge_history as _part_history
import bridge_resume as _part_resume
import bridge_login as _part_login
import bridge_js as _part_js
import bridge_updates as _part_updates
import bridge_comments as _part_comments

_choice = results._choice
_infos, _cols = results._infos, results._cols  # 兼容原来的 Python 测试入口

_ready = False
_core_override = False
_core_override_error = ['']
_core = None
_history = None


def direct_media_url(key, choice):
    from app.core import direct_media
    info, options, index = results.selection(key, choice)
    if not info:
        return ''
    url = direct_media.verify(info, options[index])
    return url if results.video(key)[0] is info else ''


def retain_result(key):
    return results.retain_result(key)


def release_result(key):
    results.release_result(key)


def init(files_dir, cache_dir, crypto=None):
    """App 启动时调用：把登录信息、下载历史等放到 App 私有目录。
    crypto：Kotlin 端的 SecureStore（encrypt / decrypt，收发都是 base64 字符串），密钥在 Android Keystore 里。"""
    global _ready, _core, _history
    if _ready:
        return
    os.environ['APPDATA'] = files_dir          # bilibili.py 把登录信息存在 %APPDATA%\\VideoDownloader
    os.environ.setdefault('HOME', files_dir)
    os.environ['TMPDIR'] = cache_dir
    # 在线更新过的解析内核（files/VideoDownloader/core_update）：必须在第一次导入 yt_dlp 之前装上
    global _core_override
    try:
        from app import core_update
        _core_override = core_update.install_override()
    except Exception as e:  # noqa: BLE001 - 更新包坏了也要能用内置版本启动
        _core_override = False
        _core_override_error[0] = str(e)
    if crypto is not None:
        # 登录信息（B站、导入的网站 cookies）加密保存：必须在第一次读取之前装上
        import base64
        from app import secure_store
        secure_store.set_backend(
            lambda data: base64.b64decode(str(crypto.encrypt(base64.b64encode(data).decode('ascii')))),
            lambda blob: base64.b64decode(str(crypto.decrypt(base64.b64encode(blob).decode('ascii')))))
    from app import core
    from app.history import History
    _core = core
    # 导入的登录信息（如 YouTube cookies）放在 App 私有目录，解析核心自动读取（和电脑版的 cookies 文件夹同一机制）
    core.COOKIE_DIR = os.path.join(files_dir, 'cookies')
    os.makedirs(core.COOKIE_DIR, exist_ok=True)
    _part_login.recover_import()
    _use_android_error_hints()
    _history = History(os.path.join(files_dir, 'history.db'))
    _ready = True


def preload():
    """App 启动、初始数据都显示出来以后，在后台先把 yt-dlp 和全部提取器加载好（1-14）：
    以前第一次解析时才加载，手机上要多等几秒（低端机更久）。返回用了多少秒（写日志用）"""
    t = time.monotonic()
    _core.yt()
    _core.new_ydl(_core.base_options(_settings(), _core._Logger()))     # 登记全部提取器（1700 多个）也要时间，一起做了
    return round(time.monotonic() - t, 2)


_plain_error = None         # 没换过说法的 friendly_error：explain.py 要靠它认出是哪一种错


def _use_android_error_hints():
    """电脑版的部分提示（「设置里」「cookies 文件夹」）在手机上找不到，换成手机版的入口。"""
    global _plain_error
    from app import explain
    explain.PHONE = True
    orig = _core.friendly_error
    if getattr(orig, '_android', False):
        return
    _plain_error = orig

    def friendly(exc, url=None):
        msg, raw = orig(exc, url)
        if msg == _core.NEED_PROXY:
            msg = '网络连接失败：这个网站在国内要开 VPN 才能连上，请确认 VPN 已打开、节点能用后重试'
        elif msg == _core.NETWORK_FAIL:
            msg = '网络连接失败：请检查网络；开着 VPN 的话换个节点再试'
        elif msg == _core.X_SENSITIVE:
            msg = ('这条推文的视频要登录 X 才能看（多半是要点「显示敏感内容」的推文）：在「设置 → 后台与网站登录 → '
                   '网站登录信息」里登录 X，并在 X 的「设置 → 隐私和安全 → 你看到的内容」里打开「显示可能含有敏感内容的媒体」，再重试')
        elif re.search(_core.YT_BLOCK, raw, re.I):
            if _yt_cookie_count():
                msg = ('YouTube 仍要求人机验证：导入的登录信息可能已失效，请重新导出后再导入'
                       '（「设置 → 后台与网站登录 → 网站登录信息」），或换一个 VPN 节点')
            else:
                msg = ('YouTube 暂时拦截了当前网络（多半是 VPN 节点被风控）：换一个节点后重试，'
                       '或在「设置 → 后台与网站登录 → 网站登录信息」里导入 YouTube 的登录信息')
        elif msg.startswith('该内容需要登录'):
            msg = '该内容需要登录：在「设置 → 后台与网站登录 → 网站登录信息」里登录这个网站（B站 在设置页顶部扫码登录）'
        elif msg == _core.NO_WRITE_ACCESS:        # 手机上不能换下载文件夹
            msg = '没有权限写入文件：在系统设置里检查本 App 的存储权限后重试'
        # 剩下的（403、私密视频…）写的是电脑版的位置
        return msg.replace('设置 → 网络与登录', '设置 → 后台与网站登录 → 网站登录信息'), raw

    friendly._android = True
    _core.friendly_error = friendly


def help_json():
    """新手帮助的文字（电脑版、手机版、使用文档/新手帮助.md 共用 app/help_guide.py）"""
    from app import help_guide
    return help_guide.as_json('phone')


def _settings():
    from app.config import Settings
    s = Settings()
    s.codec_preference = 'compat'
    return s


# ---------------------------------------------------------------- 手机能合并哪些格式
# 分开下载的视频流和音频流由随包的 FFmpeg 合并，它办不成时用系统 MediaMuxer，所以只挑后者也认的：
#   MP4：H.264 / H.265 + AAC；AV1 + AAC（安卓 14 起）
#   WebM：VP9 + Opus
# YouTube 的 2K / 4K 只有 AV1 和 VP9：能不能用、装进哪种文件，由 Kotlin 端 MediaCaps 按这台手机实测
# （能不能合并 + 有没有能解这个分辨率帧率的解码器）。
_MUX_VIDEO = {'h264', 'h265', None, 'av1', 'vp9'}
_media_caps = None
_show_hdr = True                     # 列出 HDR / 杜比视界版本
_codec_pref = 'compat'               # 编码偏好：compat 兼容优先 / quality 体积优先 / best 画质优先 / 指定编码 h264…，和电脑版同名
_CONTAINER = '_vd_container'         # 写在格式信息里：这条视频流合并成 mp4 还是 webm
_connections = 8                     # 直链多连接下载：每个文件同时用几条连接（设置里改，和电脑版同一个意思）


def set_media_caps(caps):
    """App 启动时由 Kotlin 传入 MediaCaps（container_for(codec, w, h, fps) -> 'mp4' / 'webm' / ''）。"""
    global _media_caps
    _media_caps = caps


_page_watch = None                   # 后台打开网页、自动播放，看它去请求哪些视频地址：链接 -> {title, url, html, ua, drm, hits}


def set_page_fetcher(f):
    """App 启动时由 Kotlin 传入 PageFetcher：用隐藏的网页组件打开网页，拿源码（抖音实况图）、找视频地址（没有专门解析器的网站）"""
    global _page_watch
    from app import sniffer
    _core.page_fetch = lambda url, marks: f.fetch(url, '\n'.join(marks)) or None
    _page_watch = lambda url, note=None: json.loads(f.watch(url, sniffer.AUTOPLAY_JS, 25000, note))


def set_show_hdr(on):
    global _show_hdr
    _show_hdr = bool(on)


def set_connections(n):
    """设置里改了「每个文件的连接数」（1–32）"""
    global _connections
    try:
        _connections = min(max(int(n), 1), 32)
    except (TypeError, ValueError):
        _connections = 8


def set_codec_pref(pref):
    """设置里改了编码偏好（之后新解析的视频生效）。"""
    global _codec_pref
    _codec_pref = pref if pref in _core.CODEC_PREFS else 'compat'


# Kotlin 按名字调用，保留原入口与签名。跨文件使用的回调和可变值通过本模块读取。
_only_audio = _part_formats._only_audio
_is_aac = _part_formats._is_aac
_is_opus = _part_formats._is_opus
_phone_formats = _part_formats._phone_formats
_vp9_first = _part_formats._vp9_first
_phone_options = _part_formats._phone_options
_GALLERY_SAVE = _part_formats._GALLERY_SAVE
_usable = _part_formats._usable
_merged_ext = _part_formats._merged_ext

_col_summary = _part_parse._col_summary
needs_queue = _part_parse.needs_queue
parse = _part_parse.parse
_failed = _part_parse._failed
_bili_error = _part_parse._bili_error
_bili_list_result = _part_parse._bili_list_result
_list_record = _part_parse._list_record
_list_sheet = _part_parse._list_sheet
collection_switch = _part_parse.collection_switch
collection_more = _part_parse.collection_more
bili_favorites = _part_parse.bili_favorites
_is_full_video = _part_parse._is_full_video
_playlist_result = _part_parse._playlist_result
_video_result = _part_parse._video_result
_sniff_page = _part_parse._sniff_page
_first_video = _part_parse._first_video
collection_entries = _part_parse.collection_entries
_cover_url = _part_parse._cover_url
_MAGNET_RE = _part_parse._MAGNET_RE
extract_urls = _part_parse.extract_urls
unwrap_links = _part_parse.unwrap_links
no_link_reason = _part_parse.no_link_reason

_halfway = _part_download._halfway
download = _part_download.download
_Cancelled = _part_download._Cancelled
_NET_WAIT = 180         # 连不上最多等几秒（隔 1、2、4、8、10、10… 秒试一次）。坐电梯、过隧道、切换 Wi-Fi 一般都够
_try_later = _part_download._try_later
_answers = _part_download._answers
_half_done = _part_download._half_done
_on_disk = _part_download._on_disk
_EXPIRED_RE = _part_download._EXPIRED_RE
_refresh_info = _part_download._refresh_info
_download_gallery = _part_download._download_gallery
_phone_brand = _part_download._phone_brand
_as_jpeg = _part_download._as_jpeg
_join_motion = _part_download._join_motion
_fallback_options = _part_download._fallback_options
_clear_dir = _part_download._clear_dir
_download_option = _part_download._download_option
_SafeCallback = _part_download._SafeCallback
_is_direct = _part_download._is_direct
_headers = _part_download._headers
_safe_fid = _part_download._safe_fid
_fast_path = _part_download._fast_path
_fast_download = _part_download._fast_download

_clips = _part_clip._clips
_clip_no = _part_clip._clip_no
clip_prepare = _part_clip.clip_prepare
_NoClip = _part_clip._NoClip
_clip_failed = _part_clip._clip_failed
_clip_renew_lock = _part_clip._clip_renew_lock
_clip_reader = _part_clip._clip_reader
_clip_fragments = _part_clip._clip_fragments
clip_read = _part_clip.clip_read
clip_error = _part_clip.clip_error
clip_close = _part_clip.clip_close

cover = _part_extras.cover
danmaku_prepare = _part_extras.danmaku_prepare
_download_subs = _part_extras._download_subs

history_add = _part_history.history_add
history_item = _part_history.history_item
video_resume_token = _part_resume.video_resume_token
video_resume = _part_resume.video_resume
output_identity = _part_history.output_identity
history_outputs = _part_history.history_outputs
history_details = _part_history.history_details
history_list = _part_history.history_list
history_sections = _part_history.history_sections
section_create = _part_history.section_create
parse_add = _part_history.parse_add
parse_list = _part_history.parse_list
parse_counts = _part_history.parse_counts
parse_rename = _part_history.parse_rename
parse_move = _part_history.parse_move
parse_delete = _part_history.parse_delete
parse_clear = _part_history.parse_clear
section_update = _part_history.section_update
section_hidden = _part_history.section_hidden
section_delete = _part_history.section_delete
history_move = _part_history.history_move
history_rename = _part_history.history_rename
history_delete = _part_history.history_delete
history_clear = _part_history.history_clear

save_bilibili_cookies = _part_login.save_bilibili_cookies
bili_status = _part_login.bili_status
bili_logout = _part_login.bili_logout
_qr_login = None
qr_start = _part_login.qr_start
qr_poll = _part_login.qr_poll
_YT_DOMAINS = _part_login._YT_DOMAINS
_YT_LOGIN_NAMES = _part_login._YT_LOGIN_NAMES
_AUX_DOMAINS = _part_login._AUX_DOMAINS
_SITE_NAMES = _part_login._SITE_NAMES
_site_of = _part_login._site_of
_site_label = _part_login._site_label
_cookie_files = _part_login._cookie_files
_cookie_path = _part_login._cookie_path
_yt_cookie_count = _part_login._yt_cookie_count
_login_saved = _part_login._login_saved
_print = _part_login._print
logins_check = _part_login.logins_check
login_test = _part_login.login_test
cookies_import = _part_login.cookies_import
cookies_preview = _part_login.cookies_preview
cookies_accept = _part_login.cookies_accept
site_cookies_save = _part_login.site_cookies_save
_login_expires = _part_login._login_expires
cookies_status = _part_login.cookies_status
cookies_clear = _part_login.cookies_clear

_js_engine = None
_V8_HEAD = _part_js._V8_HEAD
v8_script = _part_js.v8_script
set_js_engine = _part_js.set_js_engine
_register_v8_provider = _part_js._register_v8_provider

core_info = _part_updates.core_info
core_latest = _part_updates.core_latest
core_update = _part_updates.core_update
core_reset = _part_updates.core_reset
app_check = _part_updates.app_check
app_download = _part_updates.app_download

comments_fetch = _part_comments.comments_fetch
_net_error = _part_comments._net_error
