"""yt-dlp 内置提取器不支持（或需要 cookies）的平台：抖音、快手、微信视频号。

作为普通的 yt-dlp InfoExtractor 实现，下载、进度、重试等流程与其它站点完全一致。
"""
import importlib
import inspect
import itertools
import logging
import json
import re
import struct
import threading
import time
import zlib

from yt_dlp.extractor.common import InfoExtractor
from yt_dlp.networking import HEADRequest, Request
from yt_dlp.networking.exceptions import TransportError
from yt_dlp.utils import (
    ExtractorError,
    determine_ext,
    int_or_none,
    js_to_json,
    parse_qs,
    traverse_obj,
    url_or_none,
)

MOBILE_UA = ('Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 '
             '(KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1')
ANDROID_UA = ('Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36')
DESKTOP_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36')

_CODEC_NAMES = {b'avc1': 'h264', b'avc3': 'h264', b'hvc1': 'h265', b'hev1': 'h265',
                b'av01': 'av1', b'vp09': 'vp9'}


# ---------------------------------------------------------------- 图文（图片帖）
#
# 一个图文帖 = 一张卡片：info 里的 vd_gallery 是图片列表，core.build_options 据此给出「全部 N 张图片」等选项，
# 下载由 core.DownloadManager._download_gallery 自己做（不走 yt-dlp 的格式选择）。
# formats 里放一个占位格式（第一张图），只为让 yt-dlp 解析阶段的格式选择不报错：
# 不能写 vcodec/acodec='none'——yt-dlp 的默认选择（bv*+ba/b）会把这种格式全部滤掉，报「Requested format is not available」
# （以前抖音图文就是这样失败的）。背景音乐是普通的音频格式，照常出现在「仅音频」选项里。

GALLERY_FORMAT = 'gallery'


def image_ext(url, default='jpg'):
    """从图片地址猜扩展名（jpeg 统一写 jpg）。"""
    m = re.search(r'\.(jpe?g|png|webp|gif|heic|avif)(?:[?#~]|$)', url or '', re.I) or \
        re.search(r'[?&]format=(jpe?g|png|webp|gif)', url or '', re.I)
    ext = (m.group(1).lower() if m else default)
    return 'jpg' if ext == 'jpeg' else ext


def gallery_info(info, images, music=None):
    """把图片列表做成「图文」结果。
    images：[{'url', 'ext', 'width', 'height', 'alt_urls'?: [备用地址], 'http_headers'?, 'live'?: {'url', 'ext'},
              'thumb'?: 小图地址（选图片的网格里用；没有就用 webp 版本或原图）}]
    music：背景音乐（yt-dlp 格式 dict，可选）"""
    images = [dict(img) for img in images if img.get('url')]
    if not images:
        raise ExtractorError('图文作品中没有找到图片', expected=True)
    for img in images:
        img.setdefault('ext', image_ext(img['url']))
        if not img.get('thumb'):        # 同一张图的 webp 版本一般小一半（抖音、TikTok）
            img['thumb'] = next((u for u in [img['url'], *(img.get('alt_urls') or [])] if image_ext(u) == 'webp'),
                                img['url'])
    first = images[0]
    placeholder = {'format_id': GALLERY_FORMAT, 'url': first['url'], 'ext': first['ext'], 'format_note': '图文',
                   'width': first.get('width'), 'height': first.get('height')}
    if first.get('http_headers'):
        placeholder['http_headers'] = first['http_headers']
    out = dict(info)
    music = [m for m in (music if isinstance(music, list) else [music]) if m]
    out.update({'vd_gallery': images, 'formats': [placeholder] + music,
                'thumbnail': info.get('thumbnail') or first['url']})
    return out


def probe_mp4_header(data):
    """从 MP4 文件开头的若干字节中解析视频轨的宽、高和编码（moov 前置时有效）。"""
    width = height = codec = None
    pos = 0
    while True:
        pos = data.find(b'tkhd', pos)
        if pos < 4 or pos + 92 > len(data):
            break
        base = pos - 4  # box 起点
        version = data[base + 8]
        off = base + 8 + 4 + (32 if version == 1 else 20) + 16
        if off + 44 > len(data):
            break
        matrix_a, matrix_b = struct.unpack('>ii', data[off:off + 8])
        w, h = struct.unpack('>II', data[off + 36:off + 44])
        w, h = w >> 16, h >> 16
        if w and h:
            if matrix_a == 0 and matrix_b != 0:  # 旋转 90/270 度
                w, h = h, w
            width, height = w, h
            break
        pos += 4
    pos = 0
    while True:
        pos = data.find(b'stsd', pos)
        if pos < 4 or pos + 20 > len(data):
            break
        codec = _CODEC_NAMES.get(data[pos + 16:pos + 20])
        if codec:
            break
        pos += 4
    return width, height, codec


def mp4_info_range(head, size):
    """MP4 开头这一段里没有画面信息时，还要取哪一段（起, 止）：moov 在开头但很长（声音的表放在前面），
    或者 moov 在文件最后（作者直接上传的原文件）。不用再取、看不出来时返回 None。"""
    pos = 0
    while pos + 16 <= len(head):
        n, kind = struct.unpack('>I4s', head[pos:pos + 8])
        if n == 1:
            n = struct.unpack('>Q', head[pos + 8:pos + 16])[0]
        if n < 8:
            return None
        if kind == b'moov':
            end = min(pos + n, len(head) + (1 << 20))
            return (len(head), end - 1) if end > len(head) else None
        pos += n
        if pos > len(head):         # 跳过了一大块画面数据：后面紧跟着的就是 moov
            return (pos, min(pos + (1 << 20), size) - 1) if size and pos < size else None
    return None


def probe_mp4_duration(data):
    """MP4 文件开头（mvhd）里写的时长（秒），读不到返回 None。"""
    i = data.find(b'mvhd')
    try:
        if i < 0:
            return None
        scale, length = struct.unpack('>IQ', data[i + 24:i + 36]) if data[i + 4] else struct.unpack('>II', data[i + 16:i + 24])
        return length / scale if scale else None
    except (struct.error, IndexError):
        return None


def fix_mp4_ctts(path):
    """X 打包的 MP4 有个小毛病：ctts（每一帧推迟多久显示）这张表的版本号写错了位置，写进了后面的标志位（标志位必须是 0）。
    安卓系统检查得严，整个文件都不认：相册放不了、没有封面；电脑上的播放器不检查，所以能放。
    把这几个字节改对（画面、时间都不变）。返回改了几处。"""
    fixed = 0
    with open(path, 'r+b') as f:
        def walk(pos, stop):
            nonlocal fixed
            while pos + 8 <= stop:
                f.seek(pos)
                size, kind = struct.unpack('>I4s', f.read(8))
                head = 8
                if size == 1:
                    size, head = struct.unpack('>Q', f.read(8))[0], 16
                elif size == 0:
                    size = stop - pos
                if size < head or pos + size > stop:
                    return
                if kind in (b'moov', b'trak', b'mdia', b'minf', b'stbl'):
                    walk(pos + head, pos + size)
                elif kind == b'ctts' and size >= head + 8:
                    f.seek(pos + head)
                    data = f.read(size - head)
                    if data[:4] == b'\0\0\0\1':
                        # 推迟的时间有负数时才必须是版本 1；没有负数就写最老的版本 0，什么播放器都认
                        neg = any(data[i] & 0x80 for i in range(12, len(data), 8))
                        f.seek(pos + head)
                        f.write(b'\1\0\0\0' if neg else b'\0\0\0\0')
                        fixed += 1
                pos += size
        f.seek(0, 2)
        walk(0, f.tell())
    return fixed


# 用真的浏览器打开网页拿源码的函数 fetch(网址, 源码里要有的几段文字) → 源码或 None。电脑版是 webpage.fetch，
# 手机版是隐藏的网页组件（PageFetcher.kt）。没有（None）时不找实况图
page_fetch = None
_page_fails = 0         # 连着几次没拿到
_page_again = 0.0       # 连着两次没拿到：半小时里（到这个时刻为止）不再试，每个图文帖都白等十几秒更烦人


# 合集列表接口给的数据里已经有每个视频的全部信息：记下来，解析里面的视频时不用再去请求分享页
# （勾上百集、每集请求两三次分享页的话，抖音会要求输验证码）。{作品编号: (记下的时间, 作品)}
_douyin_items = {}
_DOUYIN_ITEM_AGE = 6 * 3600     # 图片、封面的地址带有效期，放久了就重新去取
# 分享页第一次只发一个访客编号（普通 Cookie），不给数据；带着它再去才给。每次解析用的是新的会话，像浏览器一样把它留着，
# 以后每个作品只要请求一次（实测换了 4 个作品都是第一次就给）。只在内存里，软件关掉就没了
_douyin_visitor = {}


def _known_douyin_item(aweme_id):
    at, item = _douyin_items.get(aweme_id) or (0, None)
    return item if item and time.time() - at < _DOUYIN_ITEM_AGE else None


def needs_queue(url):
    """要去请求抖音分享页的链接：单独排队慢慢解析（见 _Pace），别的网站不用陪着等。合集里已经有数据的不用排。"""
    if not DouyinShareIE.suitable(url):
        return False
    aid = DouyinShareIE.work_id(url)
    return not (aid and _known_douyin_item(aid))


class _Pace:
    """抖音的分享页请求得太快会被要求人机验证（实测两三分钟里七十多次就会，要一个小时左右才解除）：
    先放行 burst 次，之后每 every 秒放一次。碰到验证页以后 REST 秒里不再请求：再试也没用，后面排着的直接说原因。"""
    REST = 90

    def __init__(self, burst, every):
        self.burst, self.every = burst, every
        self.next = self.blocked = 0.0
        self.lock = threading.Lock()

    def wait(self):
        with self.lock:
            now = time.monotonic()
            if now < self.blocked:
                self.captcha()
            self.next = max(self.next, now - self.burst * self.every) + self.every
            delay = self.next - now
        if delay > 0:
            time.sleep(delay)
        if time.monotonic() < self.blocked:
            self.captcha()

    def captcha(self, found=False):
        if found:
            self.blocked = time.monotonic() + self.REST
        raise ExtractorError('抖音要求人机验证（这个网络解析得太频繁了）：过一个小时左右再试', expected=True)


_douyin_pace = _Pace(6, 4)


def _keep_douyin_item(a):
    """只记免费、公开的：要付费的、作者设了权限的，照旧去问分享页。"""
    paid, status = a.get('series_paid_info') or {}, a.get('status') or {}
    if (a.get('is_charge_series') or a.get('is_preview') or any(paid.values())
            or traverse_obj(a, ('entertainment_video_paid_way', 'paid_type'))
            or any(status.get(k) for k in ('is_delete', 'is_prohibited', 'private_status', 'part_see'))
            or not (a.get('images') or traverse_obj(a, ('video', 'play_addr', 'uri')))):
        return
    def only(d, *keys):
        return {k: d[k] for k in keys if d.get(k) is not None} if isinstance(d, dict) else None

    # 一个作品原样是 20～50 KB：只留 DouyinShareIE 用得到的
    video, mix = a.get('video') or {}, a.get('mix_info') or {}
    drama = a.get('playlet_info') or {}
    item = {**only(a, 'aweme_id', 'desc', 'create_time'),
            'author': only(a.get('author'), 'nickname', 'unique_id', 'short_id'),
            'statistics': only(a.get('statistics'), 'digg_count', 'comment_count'),
            'mix_info': {**only(mix, 'mix_id', 'mix_name'), 'statis': only(mix.get('statis'), 'current_episode', 'updated_to_episode')},
            'playlet_info': {**only(drama, 'total_episode'), 'statis': only(drama.get('statis'), 'current_episode')},
            'music': only(a.get('music'), 'title', 'duration', 'play_url'),
            'images': [{**only(i, 'uri', 'url_list', 'width', 'height'),
                        'video': {'play_addr': only((i.get('video') or {}).get('play_addr'), 'url_list')}}
                       for i in a.get('images') or [] if isinstance(i, dict)],
            'video': {**only(video, 'width', 'height', 'duration'),
                      **{k: only(video.get(k), 'uri', 'url_list') for k in ('cover', 'dynamic_cover', 'origin_cover')},
                      'play_addr': only(video.get('play_addr'), 'uri', 'url_list')}}
    while len(_douyin_items) >= 3000:
        _douyin_items.pop(next(iter(_douyin_items)), None)
    _douyin_items[str(a['aweme_id'])] = time.time(), item


def douyin_lives(html):
    """抖音网页版图文页的源码 → {图片编号: {'video_id', 'url', 'duration'}}，只有实况图（和图文里混排的视频）在里面。"""
    dec, text = json.JSONDecoder(), ''
    for m in re.finditer(r'self\.__pace_f\.push\(', html or ''):       # 数据分成几段，每段是一个 JS 字符串
        try:
            part, _ = dec.raw_decode(html, m.end())
        except ValueError:
            continue
        if isinstance(part, list) and len(part) > 1 and isinstance(part[1], str):
            text += part[1]
    out = {}
    for m in re.finditer(r'"images":(?=\[)', text):
        try:
            images, _ = dec.raw_decode(text, m.end())
        except ValueError:
            continue
        for img in images:
            video = img.get('video') if isinstance(img, dict) else None
            if not isinstance(video, dict) or not img.get('uri') or not video.get('uri'):
                continue
            out[img['uri']] = {'video_id': video['uri'], 'duration': (int_or_none(video.get('duration')) or 0) / 1000,
                               'url': traverse_obj(video, ('playAddr', ..., 'src', {url_or_none}), get_all=False)}
    return out


class DouyinShareIE(InfoExtractor):
    IE_NAME = 'douyin:share'
    IE_DESC = '抖音（分享页解析，免 cookies）'
    _VALID_URL = r'''(?x)https?://(?:
        v\.douyin\.com/[\w-]+|
        (?:www\.|m\.)?(?:ies)?douyin\.com/(?:share/)?(?:video|note|slides)/(?P<path_id>\d+)(?=[/?#]|$)|
        (?:www\.)?douyin\.com/[^?#]*\?(?:[^#]*&)?modal_id=(?P<modal>\d+)(?=[&#]|$)|
        (?:www\.|m\.)?(?:ies)?douyin\.com/(?:share/)?user/[^/?#]+/?\?(?:[^#]*&)?(?:aweme|modal)_id=(?P<work>\d+)(?=[&#]|$)
    )'''
    _HEADERS = {'User-Agent': MOBILE_UA, 'Referer': 'https://www.douyin.com/'}
    # 由低到高探测；ratio=default 多数时候是作者上传的原始文件
    _RATIOS = ('540p', '720p', '1080p', 'default')

    @classmethod
    def work_id(cls, url):
        # 只认作品路径或明确指向作品的参数，不能从短链附带的分享文案或跳转参数里找编号。
        m = re.match(cls._VALID_URL, url)
        return m and (m['path_id'] or m['modal'] or m['work'])

    def _real_extract(self, url):
        aweme_id, page = self.work_id(url), None
        if not aweme_id:            # 短链接会转到分享页：那一页就是要的数据，不用再请求一次
            self._be_visitor()
            _douyin_pace.wait()
            page, urlh = self._download_webpage_handle(url, None, '打开短链接', headers=self._HEADERS)
            if DouyinMixIE.suitable(urlh.url):      # 分享的是合集 / 短剧：列出里面的视频
                return self.url_result(urlh.url, DouyinMixIE)
            aweme_id = self.work_id(urlh.url)
            if not aweme_id:
                raise ExtractorError('这个抖音链接不是作品（可能是主页、直播间或音乐）：请粘贴单个视频、图文或者合集的链接', expected=True)

        item = self._fetch_item(aweme_id, page)
        title = ' '.join((item.get('desc') or '').split()) or f'抖音_{aweme_id}'     # 文案里的换行合成空格
        no = int_or_none(traverse_obj(item, ('playlet_info', 'statis', 'current_episode')))
        if no and no > 0 and str(item.get('aweme_id')) == aweme_id:
            from .collection import playlet_title
            title = playlet_title(title, no, int_or_none(item['playlet_info'].get('total_episode')))
        info = {
            'id': aweme_id,
            'title': title,
            'description': item.get('desc'),
            'uploader': traverse_obj(item, ('author', 'nickname')),
            'uploader_id': traverse_obj(item, ('author', ('unique_id', 'short_id')), get_all=False),
            'timestamp': int_or_none(item.get('create_time')),
            'like_count': int_or_none(traverse_obj(item, ('statistics', 'digg_count'))),
            'comment_count': int_or_none(traverse_obj(item, ('statistics', 'comment_count'))),
            'webpage_url': f'https://www.douyin.com/video/{aweme_id}',
        }
        mix = item.get('mix_info') or {}
        if mix.get('mix_id'):
            # 这个视频属于某个合集：卡片上显示「合集 2/120 · 选集」，点开再去读整个合集（见 collection.py）
            info['douyin_mix'] = {'id': str(mix['mix_id']), 'title': mix.get('mix_name') or '',
                                  'no': int_or_none(traverse_obj(mix, ('statis', 'current_episode'))),
                                  'total': int_or_none(traverse_obj(mix, ('statis', 'updated_to_episode')))}

        images = item.get('images')
        if images:
            return gallery_info(info, self._images(aweme_id, images), self._music(item))

        video = item.get('video') or {}
        info.update({
            'duration': (int_or_none(video.get('duration')) or 0) / 1000 or None,
            'thumbnail': self._cover(video),
            'formats': self._extract_formats(aweme_id, video),
        })
        return info

    @staticmethod
    def _cover(video):
        """封面：cover 常常是缩小、裁过的（300×400）。作者自己传了封面时 dynamic_cover 就是那张原图（编号一样）；
        没传的话它是一段会动的小图，用 origin_cover（视频里截的，没有裁）。"""
        cover, raw, origin = (video.get(k) or {} for k in ('cover', 'dynamic_cover', 'origin_cover'))
        url = lambda c: traverse_obj(c, ('url_list', 0, {url_or_none}))        # noqa: E731
        if raw.get('uri') and raw['uri'] == cover.get('uri'):
            return url(raw) or url(cover)
        return url(origin) if '300x400' in (url(cover) or '300x400') and url(origin) else url(cover)

    def _images(self, aweme_id, images):
        """图文里的全部图片。分享接口不说哪些是实况图，只有网页版说：有浏览器能用时去看一眼，拿到动态部分的视频编号，
        视频照旧从不用登录的播放接口下。没看成就只有图片。"""
        out = [(img.get('uri'), self._image(img)) for img in images]
        lives = self._lives(aweme_id)
        for uri, img in out:
            live = lives.get(uri)
            if img and live and not img.get('live'):
                play = f'https://aweme.snssdk.com/aweme/v1/play/?video_id={live["video_id"]}&line=0&ratio='
                # 原片一般是 H.265；1080p 这一档是 H.264（原片不到 1080p 时就是原来的大小）
                img['live'] = {'url': play + 'default', 'h264': play + '1080p', 'ext': 'mp4', 'http_headers': self._HEADERS,
                               'alt_urls': [live['url']] if live['url'] else [], 'duration': live['duration']}
        return [img for _, img in out if img]

    def _lives(self, aweme_id):
        global _page_fails, _page_again
        if not page_fetch or time.monotonic() < _page_again:
            return {}
        self.to_screen(f'{aweme_id}: 看看有没有实况图')
        try:
            # 网页里的数据是 JS 字符串，引号前面都有反斜杠
            html = page_fetch(f'https://www.douyin.com/note/{aweme_id}', (f'awemeId\\":\\"{aweme_id}', 'images\\":['))
        except Exception as e:  # noqa: BLE001 - 找不到实况不影响下图片
            self.report_warning(f'查实况图失败：{e}', aweme_id)
            html = None
        _page_fails = 0 if html else _page_fails + 1
        if _page_fails >= 2:
            _page_fails, _page_again = 0, time.monotonic() + 1800
        return douyin_lives(html)

    def _image(self, img):
        """图文里的一张图：url_list 里有 webp 和 jpeg 几个版本（同样的分辨率），用 jpeg（兼容性好），其余做备用。
        实况图（Live Photo）另外带一段短视频。"""
        urls = [u for u in img.get('url_list') or [] if url_or_none(u)]
        if not urls:
            return None
        jpeg = [u for u in urls if image_ext(u) == 'jpg']
        main = (jpeg or urls)[-1]
        out = {'url': main, 'ext': image_ext(main), 'alt_urls': [u for u in urls if u != main],
               'width': int_or_none(img.get('width')), 'height': int_or_none(img.get('height')),
               'http_headers': self._HEADERS}
        live = traverse_obj(img, ('video', 'play_addr', 'url_list', 0, {url_or_none}))
        if live:
            out['live'] = {'url': live.replace('/playwm/', '/play/'), 'ext': 'mp4'}
        return out

    @staticmethod
    def _music(item):
        """图文的背景音乐（没有配乐时抖音给的是一段静音，不算）。"""
        url = traverse_obj(item, ('music', 'play_url', 'url_list', 0, {url_or_none}))
        if not url:
            return None
        return {'format_id': 'music', 'url': url, 'ext': 'mp3' if '.mp3' in url else 'm4a', 'vcodec': 'none',
                'acodec': 'mp3' if '.mp3' in url else 'aac', 'format_note': '背景音乐',
                'track': traverse_obj(item, ('music', 'title', {str})),
                'duration': int_or_none(traverse_obj(item, ('music', 'duration')))}

    _SHARE = 'https://www.iesdouyin.com/'

    def _be_visitor(self):
        """打开分享页要带的两个 Cookie：反爬脚本写的 gfkadpd，和上次留下的访客编号 ttwid（见 _douyin_visitor）"""
        self._set_cookie('.iesdouyin.com', 'gfkadpd', '1243,16720')
        if _douyin_visitor and 'ttwid' not in self._get_cookies(self._SHARE):
            self._set_cookie('.iesdouyin.com', 'ttwid', _douyin_visitor['ttwid'])

    def _fetch_item(self, aweme_id, webpage=None):
        """webpage：已经打开过分享页了（短链接转过去的），先看它里面有没有数据"""
        item = _known_douyin_item(aweme_id)
        if item:
            return item
        self._be_visitor()
        res = None
        for attempt in range(8):
            # 抖音常常先给一个没有数据的空页面（没有访客编号的第一次一定是），再要一次就有了：
            # 没留编号的时候实测多数第 2 次给，少数要第 4 次。以前只试 3 次，会误报「可能已删除」
            if not webpage:
                if attempt == 4:            # 一直没有：留着的编号可能失效了，当成新来的访客重新领一个
                    _douyin_visitor.clear()
                    for c in [c for c in self.cookiejar if c.name == 'ttwid' and c.domain.endswith('iesdouyin.com')]:
                        self.cookiejar.clear(c.domain, c.path, c.name)
                if attempt > 3:
                    time.sleep(0.6)
                _douyin_pace.wait()
                webpage = self._download_webpage(
                    f'{self._SHARE}share/video/{aweme_id}/', aweme_id, f'下载分享页 ({attempt + 1})', headers=self._HEADERS)
            if '验证码中间页' in webpage[:3000]:
                _douyin_pace.captcha(found=True)
            visitor = self._get_cookies(self._SHARE).get('ttwid')
            if visitor:
                _douyin_visitor['ttwid'] = visitor.value
            data = self._search_json(
                r'window\._ROUTER_DATA\s*=', webpage, 'router data', aweme_id, default={})
            webpage = None
            res = traverse_obj(data, ('loaderData', ..., 'videoInfoRes', {dict}), get_all=False)
            if res:
                break
        if not res:
            raise ExtractorError('抖音这次没有给出作品数据，过一会儿再试', expected=True)
        items = res.get('item_list') or []
        for item in items:
            if isinstance(item, dict) and str(item.get('aweme_id')) == aweme_id:
                return item
        if items:
            raise ExtractorError('抖音返回的作品编号与链接不符，请打开目标作品重新分享', expected=True)
        reason = traverse_obj(res, ('filter_list', 0, ('detail_msg', 'filter_reason')), get_all=False)
        raise ExtractorError(f'抖音未返回作品数据{"：" + reason if reason else "（可能已删除或设为私密）"}',
                             expected=True)

    def _probe(self, aweme_id, play_url, ratio, source_side=0):
        """只读有限的头尾数据。大文件的 moov 常在末尾，不能把验证页或空响应当作视频。"""
        lower = None
        for _ in range(3 if ratio == 'default' else 2):
            h = self._request_webpage(
                Request(play_url, headers={**self._HEADERS, 'Range': 'bytes=0-65535'}, extensions={'timeout': 8}),
                aweme_id, f'探测清晰度 {ratio}', fatal=False)
            if not h:
                continue
            try:
                final = h.url
                span = re.fullmatch(r'bytes 0-(\d+)/(\d+)', h.headers.get('Content-Range') or '', re.I)
                if h.status == 206 and not span:
                    continue
                size = int(span[2]) if span else int_or_none(h.headers.get('Content-Length'))
                head = h.read(65536)
                if '验证码中间页'.encode() in head[:3000]:
                    _douyin_pace.captcha(found=True)
                if head[4:8] != b'ftyp' or (span and len(head) != min(65536, int(span[1]) + 1)):
                    continue
            except TransportError:
                continue
            finally:
                h.close()
            rest = mp4_info_range(head, size) if not all(probe_mp4_header(head)) else None
            if rest:
                more = self._request_webpage(
                    Request(final, headers={**self._HEADERS, 'Range': f'bytes={rest[0]}-{rest[1]}'},
                            extensions={'timeout': 8}), aweme_id, f'读取 {ratio} 的画面信息', fatal=False)
                if more:
                    try:
                        span = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', more.headers.get('Content-Range') or '', re.I)
                        if (more.status == 206 and span and int(span[1]) == rest[0]
                                and int(span[2]) <= rest[1] and (not size or int(span[3]) == size)):
                            left, until = int(span[2]) - rest[0] + 1, time.monotonic() + 4
                            while left > 0 and time.monotonic() < until:
                                part = more.read(min(left, 32768))
                                if not part:
                                    break
                                head += part
                                left -= len(part)
                                if all(probe_mp4_header(head)):
                                    break
                    except TransportError:
                        pass
                    finally:
                        more.close()
            dims = probe_mp4_header(head)[:2]
            if not all(dims):
                continue
            result = size, head, final if final.startswith('https://') and final != play_url else None
            if ratio == 'default' and min(dims) < source_side:
                if lower is None:
                    # 同一个入口有时先给较低档。至多补问一次，仍不可用就列出核实过的档位。
                    lower = min(dims), result
                    continue
                return lower[1] if lower[0] > min(dims) else result
            return result
        return lower[1] if lower else (None, b'', None)

    def _extract_formats(self, aweme_id, video):
        uri = traverse_obj(video, ('play_addr', 'uri'))
        src_w, src_h = int_or_none(video.get('width')), int_or_none(video.get('height'))
        if not uri:
            play = traverse_obj(video, ('play_addr', 'url_list', 0, {url_or_none}))
            if not play:
                raise ExtractorError('没有找到视频地址', expected=True)
            return [{'url': play.replace('/playwm/', '/play/'), 'format_id': 'default', 'ext': 'mp4',
                     'width': src_w, 'height': src_h, 'http_headers': self._HEADERS}]

        formats, seen_sizes = [], {}
        source_side = min(src_w or 0, src_h or 0)
        for ratio in self._RATIOS:
            play_url = f'https://aweme.snssdk.com/aweme/v1/play/?video_id={uri}&ratio={ratio}&line=0'
            size, head, verified = self._probe(aweme_id, play_url, ratio, source_side)
            if not head:
                continue
            width, height, vcodec = probe_mp4_header(head)
            identity = size, width, height, vcodec
            if size and identity in seen_sizes:
                if ratio == 'default':
                    # 同一份文件也必须换成原画入口，低档地址下次可能返回另一份。
                    seen_sizes[identity].update(format_note='原画', format_id='original', url=play_url, vd_verified_url=verified)
                continue
            fmt = {
                'url': play_url,
                'vd_verified_url': verified,
                'format_id': 'original' if ratio == 'default' else ratio,
                'format_note': '原画' if ratio == 'default' else None,
                'ext': 'mp4',
                'width': width,
                'height': height,
                'vcodec': vcodec,
                'acodec': 'aac',
                'filesize': size,
                'http_headers': self._HEADERS,
            }
            formats.append(fmt)
            if size:
                seen_sizes[identity] = fmt
        if not formats:
            raise ExtractorError('无法获取视频地址', expected=True)
        for f in formats:
            f['quality'] = (min(f['width'], f['height']) if f.get('width') and f.get('height') else 0)
        # 有的视频 default 给的不是原文件，是省流量的小文件（比如别的档有 1080p，它是 720p 的 H.265）：不能叫「原画」
        rank = lambda f: (f['quality'], f.get('filesize') or 0)         # noqa: E731
        best = max(map(rank, formats))
        for f in formats:
            if f['quality'] == best[0] and source_side > best[0]:
                f['vd_unconfirmed'] = True
            if f['format_note'] and (rank(f) < best or f['quality'] < source_side):
                f.update(format_note=None, format_id='default')
        return formats


class DouyinMixIE(InfoExtractor):
    """抖音合集、短剧：列出里面的视频，交给选集窗口勾选（每个视频再由 DouyinShareIE 解析）。
    分享页（iesdouyin.com/share/mix|playlet/detail/<id>）背后的接口不用签名，电脑网页的合集页（douyin.com/collection/<id>）也走这里。"""
    IE_NAME = 'douyin:mix'
    IE_DESC = '抖音合集 / 短剧'
    _VALID_URL = r'''(?x)https?://(?:
        (?:www\.)?iesdouyin\.com/share/(?P<kind>mix|playlet)/detail/(?P<id>\d+)|
        (?:www\.)?douyin\.com/collection/(?P<cid>\d+)
    )'''
    _HEADERS = {'User-Agent': MOBILE_UA, 'Referer': 'https://www.iesdouyin.com/'}
    _API = 'https://www.iesdouyin.com'
    _WEB = {'device_platform': 'web', 'version_code': '280500', 'version_name': '28.5.0'}
    MAX_ENTRIES = 1000      # 和选集窗口的上限一样（合集接口一页只给 15 个，1000 个要翻 67 页）

    def _real_extract(self, url):
        m = self._match_valid_url(url)
        if m.group('kind') == 'playlet':
            return self._playlet(m.group('id'))
        return self._mix(m.group('id') or m.group('cid'))

    def _mix(self, mix_id):
        detail = self._download_json(f'{self._API}/aweme/v1/mix/detail/', mix_id, '读取合集信息', headers=self._HEADERS,
                                     query={'mix_id': mix_id, 'aid': 1128, **self._WEB}, fatal=False) or {}
        mi = detail.get('mix_info') or {}
        entries = self._pages(mix_id, '合集', f'{self._API}/aweme/v1/mix/aweme/',
                              {'mix_id': mix_id, 'device_type': '', **self._WEB},
                              lambda a, data: (json.loads(data.get('item_id_to_episode') or '{}').get(a['aweme_id'])
                                               or traverse_obj(a, ('mix_info', 'statis', 'current_episode'))))
        return self.playlist_result(entries, mix_id, mi.get('mix_name') or f'抖音合集_{mix_id}',
                                    mi.get('desc'), vd_kind='合集', uploader=traverse_obj(mi, ('author', 'nickname')),
                                    playlist_count=int_or_none(traverse_obj(mi, ('statis', 'updated_to_episode'))))

    def _playlet(self, pid):
        detail = self._download_json(f'{self._API}/web/api/playlet/detail/', pid, '读取短剧信息', headers=self._HEADERS,
                                     query={'playlet_id': pid, 'aid': 1128}, fatal=False) or {}
        pi = detail.get('playlet_info') or {}
        entries = self._pages(pid, '短剧', f'{self._API}/web/api/playlet/item/list/', {'playlet_id': pid, 'aid': 1128},
                              lambda a, data: traverse_obj(a, ('playlet_info', 'statis', 'current_episode')))
        # 名字是「合集 · 丝丝小课堂」这样的，类型卡片上已经写了
        title = re.sub(r'^(?:合集|短剧)\s*·\s*', '', pi.get('playlet_name') or '') or f'抖音短剧_{pid}'
        return self.playlist_result(entries, pid, title, pi.get('desc'), vd_kind='短剧',
                                    uploader=traverse_obj(pi, ('author', 'nickname')),
                                    playlist_count=int_or_none(pi.get('total_episode')))

    def _pages(self, list_id, what, api, query, episode_of):
        entries, seen, cursor = [], set(), 0
        for page in itertools.count(1):
            if page > 20:           # 几百个视频的大合集：后面的慢一点读，免得被当成机器
                time.sleep(1)
            data = self._download_json(api, list_id, f'读取{what}第 {page} 页', headers=self._HEADERS,
                                       query={**query, 'cursor': cursor, 'count': 20})
            items = [a for a in data.get('aweme_list') or [] if a.get('aweme_id') and a['aweme_id'] not in seen]
            for a in items:
                seen.add(a['aweme_id'])
                _keep_douyin_item(a)
                entries.append(self._entry(a, int_or_none(episode_of(a, data))))
            nxt = int_or_none(data.get('cursor'))
            if not data.get('has_more') or not items or nxt is None or nxt <= cursor or len(entries) >= self.MAX_ENTRIES:
                break
            cursor = nxt
        if not entries:
            raise ExtractorError(f'这个{what}里没有视频（可能已被删除，或者设成了仅自己可见）', expected=True)
        return entries[:self.MAX_ENTRIES]

    def _entry(self, a, no):
        aid = a['aweme_id']
        ms = int_or_none(a.get('duration')) or int_or_none(traverse_obj(a, ('video', 'duration'))) or 0
        return self.url_result(f'https://www.douyin.com/video/{aid}', DouyinShareIE, aid,
                               ' '.join((a.get('desc') or '').split()) or f'抖音_{aid}',
                               duration=ms / 1000 or None, episode_number=no)


class KuaishouShareIE(InfoExtractor):
    IE_NAME = 'kuaishou:share'
    IE_DESC = '快手'
    _VALID_URL = r'''(?x)https?://(?:
        (?:v\.kuaishou\.com|v\.kuaishouapp\.com)/[\w-]+|
        (?:www\.)?kuaishou\.com/(?:f/[\w-]+|short-video/\w+)|
        (?:v\.m\.chenzhongtech\.com|m\.gifshow\.com|c\.kuaishou\.com|v\.m\.kuaishou\.com)/fw/photo/\w+
    )'''
    _HEADERS = {'User-Agent': DESKTOP_UA, 'Referer': 'https://www.kuaishou.com/'}

    def _real_extract(self, url):
        page_url = url
        if '/short-video/' not in url:
            urlh = self._request_webpage(url, None, '解析短链接', headers=self._HEADERS)
            page_url = urlh.url
        photo_id = self._search_regex(
            (r'/short-video/(\w+)', r'/photo/(\w+)', r'[?&]photoId=(\w+)'), page_url, 'photo id')
        if '/short-video/' not in page_url:
            page_url = f'https://www.kuaishou.com/short-video/{photo_id}'

        webpage = self._download_webpage(page_url, photo_id, '下载视频页', headers=self._HEADERS, fatal=False) or ''
        state = self._search_json(
            r'window\.__APOLLO_STATE__\s*=', webpage, 'apollo state', photo_id, default={})
        client = state.get('defaultClient') or {}
        photo = client.get(f'VisionVideoDetailPhoto:{photo_id}') or next(
            (v for k, v in client.items() if k.startswith('VisionVideoDetailPhoto:')), None)
        if not photo:
            # 电脑网页版经常拒绝访问（页面只返回 {"result":2}）：改用手机分享页，数据是完整的
            return self._from_mobile(photo_id)

        formats = []
        resources = traverse_obj(photo, ('videoResource', 'json', {dict})) or {}
        for codec_key, vcodec in (('h264', 'h264'), ('hevc', 'h265')):
            for rep in traverse_obj(resources, (codec_key, 'adaptationSet', ..., 'representation', ...)):
                rep_url = url_or_none(rep.get('url'))
                if not rep_url:
                    continue
                formats.append({
                    'url': rep_url,
                    'format_id': f'{codec_key}-{rep.get("qualityType") or rep.get("id")}',
                    'format_note': rep.get('qualityLabel'),
                    'ext': 'mp4',
                    'width': int_or_none(rep.get('width')),
                    'height': int_or_none(rep.get('height')),
                    'fps': int_or_none(rep.get('frameRate')),
                    'tbr': int_or_none(rep.get('avgBitrate')),
                    'filesize': int_or_none(rep.get('fileSize')),
                    'vcodec': vcodec,
                    'acodec': 'aac',
                    'http_headers': self._HEADERS,
                })
        if not formats:
            for key, vcodec in (('photoUrl', 'h264'), ('photoH265Url', 'h265')):
                if u := url_or_none(photo.get(key)):
                    formats.append({'url': u, 'format_id': key, 'ext': 'mp4', 'vcodec': vcodec,
                                    'acodec': 'aac', 'http_headers': self._HEADERS})
        if not formats:
            # 没有视频地址：多半是图集作品（电脑网页版不给图片），手机分享页里有
            return self._from_mobile(photo_id)

        author = next((v for k, v in client.items() if k.startswith('VisionVideoDetailAuthor:')), {})
        caption = ' '.join((photo.get('caption') or '').split())
        return {
            'id': photo_id,
            'title': caption or f'快手_{photo_id}',
            'description': caption,
            'uploader': author.get('name'),
            'uploader_id': author.get('id'),
            'duration': (int_or_none(photo.get('duration')) or 0) / 1000 or None,
            'timestamp': (int_or_none(photo.get('timestamp')) or 0) // 1000 or None,
            'thumbnail': url_or_none(photo.get('coverUrl')),
            'like_count': int_or_none(photo.get('realLikeCount')),
            'webpage_url': f'https://www.kuaishou.com/short-video/{photo_id}',
            'formats': formats,
        }


    _MOBILE_HEADERS = {'User-Agent': ANDROID_UA, 'Referer': 'https://m.gifshow.com/'}

    def _from_mobile(self, photo_id):
        webpage = self._download_webpage(f'https://m.gifshow.com/fw/photo/{photo_id}', photo_id,
                                         '下载手机分享页', headers=self._MOBILE_HEADERS)
        state = self._search_json(r'window\.INIT_STATE\s*=', webpage, 'init state', photo_id, default={})
        photo = next((v['photo'] for v in state.values() if isinstance(v, dict)
                      and isinstance(v.get('photo'), dict) and v['photo'].get('photoId')), None)
        if not photo:
            if 'captcha' in webpage.lower():
                raise ExtractorError('快手要求人机验证，请稍后重试', expected=True)
            raise ExtractorError('快手未返回视频数据（可能已删除或设为私密）', expected=True)
        caption = ' '.join((photo.get('caption') or '').split())
        meta = {
            'id': photo_id,
            'title': caption or f'快手_{photo_id}',
            'description': caption,
            'uploader': photo.get('userName'),
            'uploader_id': str(photo.get('userId') or '') or None,
            'timestamp': (int_or_none(photo.get('timestamp')) or 0) // 1000 or None,
            'like_count': int_or_none(photo.get('likeCount')),
            'view_count': int_or_none(photo.get('viewCount')),
            'webpage_url': f'https://www.kuaishou.com/short-video/{photo_id}',
        }
        if photo.get('photoType') not in (None, 'VIDEO'):
            return self._atlas(photo, meta)
        formats = []
        for rep in traverse_obj(photo, ('manifest', 'adaptationSet', ..., 'representation', ...)):
            rep_url = url_or_none(rep.get('url'))
            if not rep_url:
                continue
            codec = {'avc': 'h264', 'hevc': 'h265'}.get(rep.get('videoCodec'), rep.get('videoCodec'))
            formats.append({
                'url': rep_url,
                'format_id': f'{rep.get("videoCodec") or "v"}-{rep.get("qualityType") or rep.get("id")}',
                'format_note': rep.get('qualityLabel'),
                'ext': 'mp4',
                'width': int_or_none(rep.get('width')),
                'height': int_or_none(rep.get('height')),
                'fps': int_or_none(rep.get('frameRate')),
                'tbr': int_or_none(rep.get('avgBitrate')),
                'filesize': int_or_none(rep.get('fileSize')),
                'vcodec': codec,
                'acodec': 'aac',
                'http_headers': self._MOBILE_HEADERS,
            })
        if not formats:
            u = traverse_obj(photo, ('mainMvUrls', 0, 'url', {url_or_none}))
            if u:
                formats.append({'url': u, 'format_id': 'main', 'ext': 'mp4', 'width': int_or_none(photo.get('width')),
                                'height': int_or_none(photo.get('height')), 'acodec': 'aac',
                                'http_headers': self._MOBILE_HEADERS})
        if not formats:
            if self._atlas_data(photo):
                return self._atlas(photo, meta)
            raise ExtractorError('没有找到视频地址', expected=True)
        return {
            **meta,
            'duration': (int_or_none(photo.get('duration')) or 0) / 1000 or None,
            'thumbnail': traverse_obj(photo, ('coverUrls', 0, 'url', {url_or_none})),
            'formats': formats,
        }

    @staticmethod
    def _atlas_data(photo):
        return traverse_obj(photo, (('ext_params', 'extParams', None), 'atlas', {dict}), get_all=False) or {}

    def _atlas(self, photo, meta):
        """快手图集：图片地址 = https://<CDN 域名><路径>（atlas.cdn / cdnList 给域名，atlas.list 给每张图的路径），
        atlas.music 是背景音乐的路径。"""
        atlas = self._atlas_data(photo)
        cdns = [c for c in traverse_obj(atlas, (('cdn', ('cdnList', ..., 'cdn')), ...)) if isinstance(c, str)]
        cdns = list(dict.fromkeys(c.strip('/') for c in cdns if c)) or ['p2.a.yximgs.com']
        sizes = atlas.get('size') or []
        images = []
        for i, path in enumerate(atlas.get('list') or []):
            if not isinstance(path, str) or not path:
                continue
            urls = [path] if path.startswith('http') else [f'https://{c}/{path.lstrip("/")}' for c in cdns]
            size = sizes[i] if i < len(sizes) and isinstance(sizes[i], dict) else {}
            images.append({'url': urls[0], 'alt_urls': urls[1:], 'ext': image_ext(urls[0]),
                           'width': int_or_none(size.get('w')), 'height': int_or_none(size.get('h')),
                           'http_headers': self._MOBILE_HEADERS})
        if not images:
            raise ExtractorError('快手图集里没有找到图片', expected=True)
        music = atlas.get('music')
        music_fmt = None
        if isinstance(music, str) and music:
            murl = music if music.startswith('http') else f'https://{cdns[0]}/{music.lstrip("/")}'
            ext = determine_ext(murl, 'm4a')
            music_fmt = {'format_id': 'music', 'url': murl, 'ext': ext, 'vcodec': 'none',
                         'acodec': 'mp3' if ext == 'mp3' else 'aac', 'format_note': '背景音乐',
                         'http_headers': self._MOBILE_HEADERS}
        return gallery_info({**meta, 'thumbnail': traverse_obj(photo, ('coverUrls', 0, 'url', {url_or_none}))},
                            images, music_fmt)


def _tiktok_images(aweme):
    """TikTok 图集（Photo 模式）的图片：网页数据 imagePost.images[].imageURL.urlList，
    app 接口 image_post_info.images[].display_image.url_list。同一张图有 jpeg / webp / heic 几种地址，jpeg 优先。"""
    out = []
    for path, key in ((('imagePost', 'images'), ('imageURL', 'urlList')),
                      (('image_post_info', 'images'), ('display_image', 'url_list'))):
        for img in traverse_obj(aweme, (*path, ..., {dict})) or []:
            urls = [u for u in traverse_obj(img, (*key, ...)) or [] if url_or_none(u)]
            if not urls:
                continue
            urls.sort(key=lambda u: image_ext(u) != 'jpg')
            out.append({'url': urls[0], 'alt_urls': urls[1:], 'ext': image_ext(urls[0]),
                        'width': int_or_none(img.get('imageWidth') or traverse_obj(img, ('display_image', 'width'))),
                        'height': int_or_none(img.get('imageHeight') or traverse_obj(img, ('display_image', 'height')))})
        if out:
            break
    return out


def _patch_tiktok(name):
    """TikTok 图集：yt-dlp 只给背景音乐（mp3），这里把图片也取出来做成图文结果（背景音乐还在「仅音频」里）。"""
    from yt_dlp.extractor import tiktok
    base = tiktok.TikTokBaseIE
    orig = getattr(base, name, None)
    if orig is None or getattr(orig, '_vd_patched', False):
        return

    def make(orig):
        def wrapper(self, aweme_detail, *args, **kwargs):
            info = orig(self, aweme_detail, *args, **kwargs)
            flat = kwargs.get('extract_flat') or (len(args) >= 3 and args[2])
            images = [] if flat else _tiktok_images(aweme_detail)
            if not images:
                return info
            music = [f for f in info.get('formats') or [] if f.get('vcodec') == 'none']
            fields = {k: v for k, v in info.items() if k not in ('formats', 'thumbnails', 'duration')}
            fields['title'] = ' '.join((aweme_detail.get('desc') or '').split())[:100] or \
                f'{fields.get("channel") or fields.get("uploader") or "TikTok"} 的图片'
            return gallery_info(fields, images, music)
        wrapper._vd_patched = True
        return wrapper
    setattr(base, name, make(orig))


def _tiktok_photo_ie():
    from yt_dlp.extractor.tiktok import TikTokIE

    class TikTokPhotoIE(TikTokIE):
        """TikTok 图集的链接 tiktok.com/@用户/photo/<id>：yt-dlp 只认 /video/。数据和视频一样取，图片由 _patch_tiktok 处理"""
        IE_NAME = 'tiktok:photo'
        _VALID_URL = r'https?://www\.tiktokv?\.com/@(?P<user_id>[\w\.-]+)?/photo/(?P<id>\d+)'
        _TESTS = []

        @staticmethod
        def _create_url(user_id, video_id):
            return f'https://www.tiktok.com/@{user_id or "_"}/photo/{video_id}'

    return TikTokPhotoIE


class XiaoHongShuNoteIE(InfoExtractor):
    """小红书笔记：图文笔记（yt-dlp 只认视频笔记）和 xhslink.com / xhslink.cn 分享短链接（App 现在给的是 .cn）。视频笔记交回 yt-dlp 的 XiaoHongShu 提取器。

    网页里的 window.__INITIAL_STATE__ → note.noteDetailMap[id].note：type 'normal' 是图文、'video' 是视频。
    图片：imageList[].urlDefault 是网页上显示的压缩图；把其中的图片标识取出来拼成 sns-img-bd.xhscdn.com/<标识> 就是原图。
    实况图：imageList[].livePhoto + stream.h264[0].masterUrl。网页版现在要求链接带 xsec_token（分享链接里有）。"""
    IE_NAME = 'xiaohongshu:note'
    IE_DESC = '小红书'
    _VALID_URL = r'''(?x)https?://(?:
        (?:www\.)?xhslink\.(?:com|cn)/(?:[a-z]/)?[\w-]+|
        (?:www\.)?(?:xiaohongshu|rednote)\.com/(?:explore|discovery/item|user/profile/[\da-f]+)/(?P<id>[\da-f]{24})
    )'''
    _HEADERS = {'User-Agent': DESKTOP_UA, 'Referer': 'https://www.xiaohongshu.com/'}

    def _real_extract(self, url):
        note_id = self._match_valid_url(url).group('id')
        if not note_id:
            urlh = self._request_webpage(url, None, '解析短链接', headers=self._HEADERS)
            url = urlh.url
            note_id = self._search_regex(r'/(?:explore|discovery/item|user/profile/[\da-f]+)/([\da-f]{24})',
                                         url, 'note id')
        webpage = self._download_webpage(url, note_id, '下载笔记页', headers=self._HEADERS)
        state = self._search_json(r'window\.__INITIAL_STATE__\s*=', webpage, 'initial state', note_id,
                                  transform_source=js_to_json, default={})
        note = traverse_obj(state, ('note', 'noteDetailMap', note_id, 'note', {dict})) or \
            traverse_obj(state, ('note', 'noteDetailMap', ..., 'note', {dict}), get_all=False) or {}
        if not note:
            if '/login' in url or 'login' in (self._og_search_title(webpage, default='') or '').lower():
                self.raise_login_required('小红书要求登录后才能看这篇笔记')
            raise ExtractorError('小红书没有返回笔记内容：链接要带分享时的 xsec_token（从 App / 网页的「分享」复制完整链接），'
                                 '或者笔记已删除', expected=True)
        user = note.get('user') or {}
        title = ' '.join((note.get('title') or note.get('desc') or '').split())[:100] or f'小红书_{note_id}'
        info = {
            'id': note_id, 'title': title, 'description': note.get('desc'),
            'uploader': user.get('nickname') or user.get('nickName'), 'uploader_id': user.get('userId'),
            'timestamp': (int_or_none(note.get('time')) or 0) // 1000 or None,
            'like_count': int_or_none(traverse_obj(note, ('interactInfo', 'likedCount'))),
            'comment_count': int_or_none(traverse_obj(note, ('interactInfo', 'commentCount'))),
            'tags': traverse_obj(note, ('tagList', ..., 'name', {str})),
            'webpage_url': url,
        }
        if note.get('type') == 'video':
            return {**info, **self._video(note)}
        images = []
        for img in note.get('imageList') or []:
            shown = url_or_none(img.get('urlDefault') or img.get('url')) or \
                traverse_obj(img, ('infoList', ..., 'url', {url_or_none}), get_all=False)
            if not shown:
                continue
            token = '/'.join(shown.split('?')[0].split('/')[5:]).split('!')[0]
            # 原图常常是 HEIC / PNG：要服务器转成原分辨率的 JPEG（imageView2/format/jpg，实测 4936×6581 原样给），
            # 哪儿都能打开；转不了再要原文件，最后才是网页上的压缩图
            urls = ([f'https://sns-img-bd.xhscdn.com/{token}?imageView2/format/jpg',
                     f'https://ci.xiaohongshu.com/{token}?imageView2/format/jpg',
                     f'https://sns-img-bd.xhscdn.com/{token}'] if token else []) + [shown]
            out = {'url': urls[0], 'alt_urls': urls[1:], 'ext': 'jpg' if token else image_ext(shown, 'webp'),
                   'width': int_or_none(img.get('width')), 'height': int_or_none(img.get('height')),
                   'http_headers': self._HEADERS, 'thumb': url_or_none(img.get('urlPre')) or shown}
            live = traverse_obj(img, ('stream', ('h264', 'h265'), ..., ('masterUrl', ('backupUrls', ...)),
                                      {url_or_none}), get_all=False)
            if img.get('livePhoto') and live:
                out['live'] = {'url': live, 'ext': 'mp4'}
            images.append(out)
        return gallery_info(info, images)

    def _video(self, note):
        """视频笔记（和 yt-dlp 的 XiaoHongShu 提取器取法一样，只是不用再下载一遍网页，标题、作者也齐全）"""
        formats = []
        for codec, streams in (traverse_obj(note, ('video', 'media', 'stream', {dict})) or {}).items():
            for st in streams or []:
                urls = [u for u in [st.get('masterUrl'), *(st.get('backupUrls') or [])] if url_or_none(u)]
                if not urls:
                    continue
                formats.append({
                    'url': urls[0], 'url_candidates': urls if len(urls) > 1 else None,
                    'format_id': f'{codec}-{st.get("qualityType") or st.get("streamType") or len(formats)}',
                    'ext': 'mp4', 'width': int_or_none(st.get('width')), 'height': int_or_none(st.get('height')),
                    'fps': int_or_none(st.get('fps')), 'vcodec': st.get('videoCodec') or codec,
                    'acodec': st.get('audioCodec'), 'tbr': int_or_none(st.get('avgBitrate'), 1000),
                    'filesize': int_or_none(st.get('size')), 'http_headers': self._HEADERS,
                })
        for f in formats:
            if not f.get('url_candidates'):
                f.pop('url_candidates', None)
        if not formats:
            raise ExtractorError('小红书视频笔记里没有找到视频地址', expected=True)
        cover = traverse_obj(note, ('imageList', 0, ('urlDefault', 'url'), {url_or_none}), get_all=False)
        return {'formats': formats, 'thumbnail': cover,
                'duration': int_or_none(traverse_obj(note, ('video', 'capa', 'duration')))}


# 报错里有这几个字：要先登录一次元宝（卡片上给按钮，见 core.YUANBAO_PAGE、explain.py、login_check.SITES）
YUANBAO_PAGE = '腾讯元宝网页'


class BilibiliOpusIE(InfoExtractor):
    """B站 的图文：动态里的图片、专栏文章。现在都是 bilibili.com/opus/<编号> 这种网页，旧的专栏地址（read/cv…）会跳过去。
    yt-dlp 只认动态里的视频，图文报「No valid video URL found」。

    网页里的 window.__INITIAL_STATE__ → detail.modules：正文里一段段的图（module_content.paragraphs[].pic.pics）和
    顶上的大图（module_top.display.album.pics，文章里的头几张会在这里再出现一次），都是原图地址，不用登录。实况图带 live_url。
    不是图文的动态（视频、转发、纯文字）这个网页里没有数据：交回 yt-dlp 的 BiliBiliDynamic。"""
    IE_NAME = 'bilibili:opus'
    IE_DESC = 'B站'
    _VALID_URL = r'''(?x)https?://(?:
        (?:(?:www|m)\.)?bilibili\.com/(?:opus|dynamic)/(?P<id>\d+)|
        t\.bilibili\.com/(?P<dyn>\d+)|
        (?:(?:www|m)\.)?bilibili\.com/read/(?:cv|mobile/|mobile\?id=)(?P<cv>\d+)
    )'''
    _HEADERS = {'User-Agent': DESKTOP_UA, 'Referer': 'https://www.bilibili.com/'}

    def _real_extract(self, url):
        m = self._match_valid_url(url)
        post_id, cv = m.group('id') or m.group('dyn'), m.group('cv')
        page = f'https://www.bilibili.com/read/cv{cv}/' if cv else f'https://www.bilibili.com/opus/{post_id}'
        webpage, urlh = self._download_webpage_handle(page, post_id or cv, '下载图文页', headers=self._HEADERS)
        post_id = post_id or self._search_regex(r'/opus/(\d+)', urlh.url, 'opus id', default=None) or f'cv{cv}'
        detail = traverse_obj(self._search_json(r'window\.__INITIAL_STATE__\s*=', webpage, 'initial state', post_id, default={}),
                              ('detail', {dict})) or {}
        images = self._images(detail)
        if not images:
            return self._not_images(post_id, cv)
        modules = traverse_obj(detail, ('modules', ..., {dict}))
        author = traverse_obj(modules, (..., 'module_author', {dict}), get_all=False) or {}
        text = '\n'.join(filter(None, (
            ''.join(traverse_obj(para, ('text', 'nodes', ..., ('word', 'rich'), ('words', 'text'), {str})))
            for para in traverse_obj(modules, (..., 'module_content', 'paragraphs', ..., {dict})))))
        title = traverse_obj(modules, (..., 'module_title', 'text', {str}), get_all=False) or \
            re.sub(r'\s*-\s*哔哩哔哩\s*$', '', traverse_obj(detail, ('basic', 'title', {str})) or '') or text
        return gallery_info({
            'id': post_id, 'title': ' '.join(title.split())[:100] or f'B站图文_{post_id}', 'description': text or None,
            'uploader': author.get('name'), 'uploader_id': str(author['mid']) if author.get('mid') else None,
            'timestamp': int_or_none(author.get('pub_ts')),
            'like_count': int_or_none(traverse_obj(modules, (..., 'module_stat', 'like', 'count'), get_all=False)),
            'comment_count': int_or_none(traverse_obj(modules, (..., 'module_stat', 'comment', 'count'), get_all=False)),
            'webpage_url': f'https://www.bilibili.com/opus/{post_id}' if post_id.isdigit() else page,
        }, images)

    def _images(self, detail):
        out, seen = [], set()
        for pic in traverse_obj(detail, ('modules', ..., 'module_content', 'paragraphs', ..., 'pic', 'pics', ..., {dict})) + \
                traverse_obj(detail, ('modules', ..., 'module_top', 'display', 'album', 'pics', ..., {dict})):
            src = re.sub(r'^(?:https?:)?//', 'https://', pic.get('url') or '').split('@')[0]       # @ 后面是缩小、转格式的参数
            if not url_or_none(src) or src in seen:
                continue
            seen.add(src)
            img = {'url': src, 'width': int_or_none(pic.get('width')), 'height': int_or_none(pic.get('height')),
                   'http_headers': self._HEADERS, 'thumb': src + '@480w.webp'}
            live = url_or_none(re.sub(r'^//', 'https://', pic.get('live_url') or ''))
            if live:
                img['live'] = {'url': live, 'ext': 'mp4'}
            out.append(img)
        return out

    def _not_images(self, post_id, cv):
        """没有图：可能是带视频的动态，问 yt-dlp 原来的解析器；它也找不到就说清楚"""
        if not cv and post_id.isdigit():
            try:
                return self._downloader.get_info_extractor('BiliBiliDynamic').extract(f'https://t.bilibili.com/{post_id}')
            except ExtractorError:
                pass
        raise ExtractorError('这条 B站 动态 / 专栏里没有找到图片或视频：转发和纯文字的下载不了；'
                             '仅粉丝可见或已删除的也读不到（可以在「网站登录」里登录 B站 后再试）', expected=True)


class WeixinChannelsIE(InfoExtractor):
    """微信视频号。微信自己的网页只给标题和封面，视频要在微信里看；腾讯元宝的网页也能看。所以分两步，
    都是那两个网页自己会发的请求，没有签名，也不用抓包、装证书：
    1. 把分享链接交给元宝，换到「能播放的网页」的地址，里面带着观看凭证（token、eid，管一天左右）；
    2. 带着凭证去问那个播放网页的接口，拿到视频地址：H.264、H.265 各一个，不加密，支持断点续传。图文是图片列表。
    元宝要认人（Cookie 里的 hy_token，管 60 天）：请用户在「网站登录」里登录一次元宝。用普通浏览器打开时，网站有时自己就给一个
    访客身份，不用登录；程序控制的浏览器（X-webdriver）和手机的网页组件不给。不去骗它，就走登录这条路。"""
    IE_NAME = 'weixin:channels'
    IE_DESC = '微信视频号'
    _VALID_URL = r'''(?x)https?://(?:
        weixin\.qq\.com/sph/(?P<id>[\w-]+)|
        channels\.weixin\.qq\.com/(?:finder-preview|web)/pages/(?:sph|feed)/?\?[^\#]*?\b(?:id|eid)=
    )'''
    _YUANBAO = 'https://yuanbao.tencent.com'
    _WEIXIN = 'https://channels.weixin.qq.com'

    def _real_extract(self, url):
        query = parse_qs(url)
        code = self._match_valid_url(url).group('id') or traverse_obj(query, ('id', 0))
        token, eid = (traverse_obj(query, (k, 0)) for k in ('token', 'eid'))
        if code:
            token, eid = self._ask_yuanbao(code)
        elif not token:
            raise ExtractorError('这个链接只能在微信里打开：在视频号里点分享 →「复制链接」，粘贴 weixin.qq.com/sph/ 开头的那种', expected=True)
        code = code or 'feed'
        res = self._post(f'{self._WEIXIN}/finder-preview/api/feed/get_feed_info', code, '读取视频信息',
                         {'baseReq': {'generalToken': token}, 'exportId': eid}, f'{self._WEIXIN}/finder-preview/pages/feed')
        data = res.get('data') or {}
        feed, name = data.get('feedInfo') or {}, traverse_obj(data, ('authorInfo', 'nickname', {str})) or ''
        if not feed:
            why = traverse_obj(data, ('errMsg', ('title', 'content'), {str}), get_all=False) or res.get('errMsg')
            raise ExtractorError(f'视频号没有返回作品数据（{why or "可能已删除或设为私密"}）', expected=True)
        text = feed.get('description') or ''
        made = int_or_none(feed.get('createtime'))
        info = {
            # 同一个视频每个人分享出来的短码不一样：用作者 + 发布时间认，「已下载过」才对得上
            'id': f'{made}{zlib.crc32(name.encode()):08x}' if made and name else code,
            'title': ' '.join(text.split()) or f'{name or "视频号"}的作品',
            'description': text,
            'uploader': name or None,
            'timestamp': made,
            # 两个数：爱心是「赞」（fav），大拇指是「推荐」（like）
            'like_count': self._count(feed.get('favCountFmt')),
            'comment_count': self._count(feed.get('commentCountFmt')),
            'thumbnail': url_or_none(feed.get('coverUrl')),
            'webpage_url': f'https://weixin.qq.com/sph/{code}' if code != 'feed' else url,
        }
        images = [{'url': u, 'ext': image_ext(u)} for u in traverse_obj(feed, ('picInfo', ..., 'url', {url_or_none}))]
        if images:
            return gallery_info(info, images)
        formats = [f for f in (self._format(feed, k, code) for k in ('h264', 'h265')) if f]
        if not formats:
            video = url_or_none(feed.get('videoUrl'))
            if not video:
                raise ExtractorError('这个视频号作品里没有视频（直播、付费内容只能在微信里看）', expected=True)
            formats = [{'url': video, 'format_id': 'mp4', 'ext': 'mp4'}]
        info.update(formats=formats, duration=next((f['duration'] for f in formats if f.get('duration')), None))
        return info

    def _post(self, url, video_id, note, body, referer):
        return self._download_json(url, video_id, note, data=json.dumps(body).encode(), expected_status=(400, 401, 403), headers={
            'Content-Type': 'application/json', 'User-Agent': DESKTOP_UA,
            'Origin': '/'.join(referer.split('/')[:3]), 'Referer': referer})

    def _ask_yuanbao(self, code):
        """分享链接 → (token, eid)"""
        if not self._get_cookies(self._YUANBAO).get('hy_token'):
            raise ExtractorError(f'第一次解析视频号，要先在{YUANBAO_PAGE}上登录一次，以后就能直接解析', expected=True)
        res = self._post(f'{self._YUANBAO}/api/weixin/get_parse_result', code, '问元宝这个视频在哪看',
                         {'type': 'video_channel_url', 'url': f'https://weixin.qq.com/sph/{code}', 'scene': 1}, f'{self._YUANBAO}/')
        if res.get('error'):            # 401：{'error': {'code': '20000', …}}
            raise ExtractorError(f'{YUANBAO_PAGE}的登录过期了：重新登录一次就能接着解析视频号', expected=True)
        if not isinstance(res.get('data'), dict):
            why = traverse_obj(res, (('msg', 'message'), {str}), get_all=False)
            raise ExtractorError('元宝没有给出结果' + (f'（{why}）' if why else '') + '，过一会儿再试', expected=True)
        query = parse_qs(traverse_obj(res, ('data', 'playable_url', {url_or_none})) or '')
        if not query.get('token') or not query.get('eid'):
            raise ExtractorError('没有找到这个视频号作品：链接不对，或者作者已经删除、设为私密', expected=True)
        return query['token'][0], query['eid'][0]

    def _format(self, feed, codec, video_id):
        """一种编码的视频。接口不说分辨率和大小：读一点文件开头就知道了。有时列了地址其实没有这个文件，就不要"""
        url = traverse_obj(feed, (f'{codec}VideoInfo', 'videoUrl', {url_or_none}))
        urlh = url and self._request_webpage(url, video_id, f'查看 {codec} 版本', errnote=f'没有 {codec} 版本', fatal=False,
                                             headers={'Range': 'bytes=0-65535'})
        if not urlh:
            return None
        head = urlh.read(65536)
        width, height, vcodec = probe_mp4_header(head)
        return {'url': url, 'format_id': codec, 'ext': 'mp4', 'width': width, 'height': height, 'vcodec': vcodec or codec,
                'acodec': 'aac', 'duration': probe_mp4_duration(head),
                'filesize': int_or_none(self._search_regex(r'/(\d+)$', urlh.headers.get('Content-Range') or '', 'size', default=None))}

    @staticmethod
    def _count(text):
        """'2406'、'2.9万'、'10万+' → 数字"""
        m = re.match(r'([\d.]+)\s*([万亿]?)', str(text or ''))
        return round(float(m.group(1)) * {'': 1, '万': 1e4, '亿': 1e8}[m.group(2)]) if m else None


CUSTOM_EXTRACTORS = (DouyinShareIE, DouyinMixIE, KuaishouShareIE, XiaoHongShuNoteIE, BilibiliOpusIE, WeixinChannelsIE)


# 本程序会替换的内核接口。每组一起安装一次；FFmpeg 和 X 各有两个互相依赖的入口。
# 值是模块、类、函数名和参数（? 可选，: 只能按名字传）。升级时先核对，不能盲目套用旧签名。
PATCHES = {
    'bilibili': [('extractor.bilibili', 'BilibiliBaseIE', 'extract_formats', 'self play_info')],
    'twitter': [('extractor.twitter', 'TwitterIE', '_extract_status', 'self twid'),
                ('extractor.twitter', 'TwitterIE', '_real_extract', 'self url')],
    'instagram': [('extractor.instagram', 'InstagramBaseIE', '_extract_product', 'self product_info video_id? get_comments?')],
    'tiktok_web': [('extractor.tiktok', 'TikTokBaseIE', '_parse_aweme_video_web', 'self aweme_detail webpage_url video_id extract_flat?')],
    'tiktok_app': [('extractor.tiktok', 'TikTokBaseIE', '_parse_aweme_video_app', 'self aweme_detail')],
    'direct': [('YoutubeDL', '', 'get_suitable_downloader', 'info_dict params? default? protocol? to_stdout?')],
    'manifest': [('downloader.hls', 'HlsFD', 'can_download', 'manifest info_dict allow_unplayable_formats?')],
    'marker': [('downloader.fragment', 'FragmentFD', '_write_ytdl_file', 'self ctx')],
    'retry': [('downloader.fragment', 'HttpQuietDownloader', 'report_retry', 'self err count retries frag_index? fatal?')],
    'part': [('downloader.fragment', 'FragmentFD', '_download_fragment', 'self ctx frag_url info_dict headers? request_data?')],
    'append': [('downloader.fragment', 'FragmentFD', 'download_and_append_fragments',
                'self ctx fragments info_dict :is_fatal? :pack_func? :finish_func? :tpe? :interrupt_trigger?')],
    'ffmpeg': [('downloader.external', 'FFmpegFD', '_call_downloader', 'self tmpfilename info_dict'),
               ('downloader.external', '', 'Popen', 'args *remaining :env? :text? :shell? **kwargs')],
    'urlopen': [('YoutubeDL', 'YoutubeDL', 'urlopen', 'self req')],
    'ffprog': [('postprocessor.ffmpeg', 'FFmpegPostProcessor', 'real_run_ffmpeg',
                'self input_path_opts output_path_opts :expected_retcodes?')],
}
_patch_lock = threading.RLock()
_attempted = set()
_log = logging.getLogger(__name__)


def check_patch(key):
    for module, cls, name, params in PATCHES[key]:
        owner = importlib.import_module('yt_dlp.' + module)
        owner = getattr(owner, cls) if cls else owner
        if key == 'ffmpeg' and name not in vars(owner):
            raise AttributeError(name)
        target = getattr(owner, name)
        signature = inspect.signature(target)
        kinds = {inspect.Parameter.KEYWORD_ONLY: ':', inspect.Parameter.VAR_POSITIONAL: '*',
                 inspect.Parameter.VAR_KEYWORD: '**', inspect.Parameter.POSITIONAL_OR_KEYWORD: ''}
        actual = [kinds[p.kind] + p.name + ('?' if p.default is not p.empty else '')
                  for p in signature.parameters.values()]
        if not callable(target) or actual != params.split():
            raise TypeError(f'{module}.{name} 参数已变')


def install_once(key, apply):
    with _patch_lock:
        if key in _attempted:
            return
        _attempted.add(key)
        try:
            check_patch(key)
            apply()
        except Exception as exc:
            _log.warning('内核补丁 %s 未启用：%s', key, exc)


def register(ydl):
    """全局补丁只做一次。每个解析器都要单独登记自定义站点。"""
    from . import fastfd, fragfix
    install_once('bilibili', _patch_bilibili)
    install_once('twitter', _patch_twitter)
    install_once('instagram', _patch_instagram)
    for key in ('tiktok_web', 'tiktok_app'):
        install_once(key, lambda k=key: _patch_tiktok(PATCHES[k][0][2]))
    install_once('direct', fastfd.install)
    for key in ('manifest', 'marker', 'retry', 'part', 'append'):
        install_once(key, lambda k=key: fragfix.install(k))
    for ie in (*CUSTOM_EXTRACTORS, _tiktok_photo_ie):
        try:
            cls = ie() if ie is _tiktok_photo_ie else ie
            ydl.add_info_extractor(cls())
        except Exception as exc:
            _log.warning('自定义提取器 %s 未启用：%s', ie.__name__, exc)
    ydl.add_default_info_extractors()


# ---------------------------------------------------------------- B站 下载节点
#
# B站 给每条视频/音频流一个主地址 + 几个备用地址。主地址大多是 PCDN（借用别人家宽带的 P2P 节点，
# 如 xy*.mcdn.bilivideo.cn:8082、*.mountaintoys.cn:4483），速度很不稳定，有时只有几十 KB/s；
# 备用地址里的官方 CDN（upos-sz-*.bilivideo.com、cn-*.bilivideo.com）通常快十几倍。
# yt-dlp 只用主地址，这里把全部地址收集到 format['url_candidates']，官方节点排前面，
# 下载前再由 fastdl.rank_urls 实测挑最快的。

_PCDN_HOST = re.compile(r'\.mcdn\.bilivideo\.(?:cn|com)$|\.szbdyd\.com$|mountaintoys\.cn$')
# 同一个 upos 地址换成这些官方镜像域名也能下（签名不绑定域名），给测速多几个选择
_BILI_MIRRORS = ('upos-sz-mirrorali.bilivideo.com', 'upos-sz-mirrorhw.bilivideo.com',
                 'upos-sz-mirrorcos.bilivideo.com')


def _is_pcdn(url):
    from urllib.parse import urlparse
    p = urlparse(url)
    return bool(_PCDN_HOST.search(p.hostname or '')) or p.port not in (None, 80, 443)


def bili_url_candidates(base, backups):
    """官方节点（B站 给的备用地址 → 镜像域名）在前，PCDN 节点在后。"""
    from urllib.parse import urlparse
    urls = [u for u in [base, *backups] if u]
    official = [u for u in urls if not _is_pcdn(u)]
    pcdn = [u for u in urls if _is_pcdn(u)]
    src = next((u for u in urls if urlparse(u).path.startswith('/upgcxcode/')), None)
    mirrors = []
    if src:
        p = urlparse(src)
        mirrors = [p._replace(scheme='https', netloc=h).geturl() for h in _BILI_MIRRORS]
    return list(dict.fromkeys(official + mirrors + pcdn))


def _patch_bilibili():
    from yt_dlp.extractor import bilibili as bili
    orig = bili.BilibiliBaseIE.extract_formats
    if getattr(orig, '_vd_patched', False):
        return

    def extract_formats(self, play_info):
        formats = orig(self, play_info)
        backups = {}
        streams = list(traverse_obj(play_info, ('dash', (None, 'dolby'), ('video', 'audio'), ..., {dict})) or [])
        flac = traverse_obj(play_info, ('dash', 'flac', 'audio', {dict}))
        if flac:
            streams.append(flac)
        for s in streams:
            base = traverse_obj(s, 'baseUrl', 'base_url', 'url')
            if base:
                backups[base] = list(traverse_obj(s, 'backupUrl', 'backup_url', default=None) or [])
        for d in play_info.get('durl') or []:
            if d.get('url'):
                backups[d['url']] = list(d.get('backup_url') or [])
        for f in formats:
            if f.get('url') in backups and not f.get('fragments'):
                cands = bili_url_candidates(f['url'], backups[f['url']])
                if len(cands) > 1:
                    f['url_candidates'] = cands
                    f['url'] = cands[0]          # 不测速时也至少避开 PCDN
        return formats

    extract_formats._vd_patched = True
    bili.BilibiliBaseIE.extract_formats = extract_formats


# ---------------------------------------------------------------- X / Instagram 的图片
#
# yt-dlp 只取视频：纯图片的推文报「No video could be found in this tweet」，纯图片的 Instagram 帖子报
# 「No video formats found」，图文混合的只留视频。它其实已经把整条帖子的数据拿到了，这里在它的提取器上打补丁，
# 从同一份数据里把图片也取出来：纯图片 → 一个图文结果；图文混合 → 视频照旧一个视频一个结果，再加一个图文结果。

def _tweet_photos(status):
    """推文里的图片（本身没有就看引用的那条）。原图地址：?format=jpg&name=orig。"""
    for st in (status or {}, (status or {}).get('quoted_status') or {}):
        media = traverse_obj(st, ('extended_entities', 'media', lambda _, m: m['type'] == 'photo', {dict})) or []
        photos = []
        for m in media:
            src = url_or_none(m.get('media_url_https') or m.get('media_url'))
            if not src:
                continue
            ext = image_ext(src)
            base = re.sub(r'\.\w+$', '', src.split('?')[0])
            orig = traverse_obj(m, ('original_info', {dict})) or {}
            photos.append({'url': f'{base}?format={ext}&name=orig', 'ext': ext,
                           'alt_urls': [f'{base}?format={ext}&name=4096x4096', f'{base}?format={ext}&name=large'],
                           'thumb': f'{base}?format={ext}&name=small',
                           'width': int_or_none(orig.get('width')), 'height': int_or_none(orig.get('height'))})
        if photos:
            return photos
    return []


def _tweet_has_video(status):
    media = traverse_obj(status, ((None, 'quoted_status'), 'extended_entities', 'media', ..., 'type')) or []
    return any(t != 'photo' for t in media) or bool((status or {}).get('card'))


def _tweet_gallery(ie, status, twid, photos):
    user = status.get('user') or {}
    text = traverse_obj(status, (('full_text', 'text'), {str}), get_all=False) or ''
    text = re.sub(r'\s*https?://t\.co/\S+', '', text).strip()      # 末尾的 t.co 链接就是图片本身
    title = ' '.join(text.split())[:100] or f'{user.get("name") or "X"} 的图片'
    sn = user.get('screen_name')
    from yt_dlp.utils import unified_timestamp
    info = {
        'id': twid, 'title': title, 'description': text,
        'uploader': user.get('name'), 'uploader_id': sn,
        'channel_id': str(status.get('user_id_str') or user.get('id_str') or '') or None,
        'timestamp': unified_timestamp(status.get('created_at')),
        'like_count': int_or_none(status.get('favorite_count')),
        'repost_count': int_or_none(status.get('retweet_count')),
        'comment_count': int_or_none(status.get('reply_count')),
        'age_limit': 18 if status.get('possibly_sensitive') else 0,
        'webpage_url': f'https://x.com/{sn or "i/web"}/status/{twid}',
    }
    return gallery_info(info, photos)


def _mark_tweet_gifs(ie, result, twid):
    """推文里的动图：X 在上传时就把 GIF 转成了没有声音的 MP4，yt-dlp 当成普通视频、什么都没标。
    标上「这是动图」和尺寸、大小：清晰度列表里才会给出「存成 GIF」，不会多出没用的「仅音频」。"""
    entries = [result]
    if result.get('_type') == 'playlist':
        entries = result['entries'] = list(result.get('entries') or [])
    for info in entries:
        fs = (info or {}).get('formats') or []
        if len(fs) != 1 or '/tweet_video/' not in (fs[0].get('url') or ''):
            continue
        f = fs[0]
        info['vd_gif'] = True
        f.update({'vcodec': 'avc1', 'acodec': 'none'})
        orig = next((t for t in info.get('thumbnails') or [] if t.get('id') == 'orig'), {})
        if orig.get('width') and orig.get('height'):
            f.update({'width': orig['width'], 'height': orig['height']})
        resp = ie._request_webpage(HEADRequest(f['url']), twid, note=False, errnote=False, fatal=False)
        size = int_or_none(resp.headers.get('Content-Length')) if resp else None
        if size:
            f['filesize'] = size
    return result


def _tweet_gif_at(status, index):
    """链接写着「/video/N」、第 N 个媒体却是动图时，返回这个媒体；不是这种情况返回 None。
    X 手机端分享动图给的就是这种链接，yt-dlp 只认 type 是 video 的，会报「Media #N is not a video」。
    第 N 个怎么数和 yt-dlp 一样：先看本条推文的全部媒体（图片也算），本条没有再看引用的那条。"""
    media = traverse_obj(status, ((None, 'quoted_status'), 'extended_entities', 'media', int(index) - 1, {dict}), get_all=False)
    return media if media and media.get('type') == 'animated_gif' else None


def _pick_tweet_media(result, media):
    """整条推文的解析结果里只留指定的那个媒体（按媒体编号对）；对不上就整条都给，不让解析落空"""
    mid = str(media.get('id_str') or media.get('id') or '')
    entries = list(result.get('entries') or []) if result.get('_type') == 'playlist' else [result]
    return next((e for e in entries if mid and str((e or {}).get('id') or '') == mid), result)


def _patch_twitter():
    from yt_dlp.extractor import twitter as tw
    ie_cls = tw.TwitterIE
    if getattr(ie_cls._real_extract, '_vd_patched', False):
        return
    orig_status, orig_extract = ie_cls._extract_status, ie_cls._real_extract

    def _extract_status(self, twid):
        # 同一次解析里只取一次（下面先取来看有没有图片，yt-dlp 自己的提取再用这份）
        cache = self.__dict__.setdefault('_vd_status', {})
        if twid not in cache:
            cache[twid] = orig_status(self, twid)
        return cache[twid]

    def _real_extract(self, url):
        self._vd_status = {}
        twid, index = self._match_valid_url(url).group('id', 'index')
        if index and '/photo/' in url:
            url, index = url.split('/photo/')[0], None      # 「…/photo/2」：整条推文的图片都给出来
        status = self._extract_status(twid)
        photos = _tweet_photos(status)
        if photos and not _tweet_has_video(status):
            return _tweet_gallery(self, status, twid, photos)
        gif = _tweet_gif_at(status, index) if index else None
        if gif:     # 「…/video/2」指的是动图：按不带编号的链接解析整条，再只留这一个（和指向视频时一样）
            whole = orig_extract(self, url[:self._match_valid_url(url).end('id')])
            return _mark_tweet_gifs(self, _pick_tweet_media(whole, gif), twid)
        result = _mark_tweet_gifs(self, orig_extract(self, url), twid)
        if not photos or index:
            return result
        gallery = _tweet_gallery(self, status, twid, photos)
        if result.get('_type') == 'playlist':
            result['entries'] = [*result['entries'], gallery]
            return result
        if result.get('_type') in ('url', 'url_transparent'):
            return gallery
        return self.playlist_result([result, gallery], twid, gallery['title'])

    _real_extract._vd_patched = True
    ie_cls._extract_status = _extract_status
    ie_cls._real_extract = _real_extract


def _ig_image(media):
    cand = traverse_obj(media, ('image_versions2', 'candidates', lambda _, v: url_or_none(v['url']), {dict})) or []
    if not cand:
        return None
    best = max(cand, key=lambda c: (c.get('width') or 0) * (c.get('height') or 0))
    small = [c for c in cand if (c.get('width') or 0) >= 240] or cand          # 小图：宽 240 以上里最小的
    thumb = min(small, key=lambda c: (c.get('width') or 0) * (c.get('height') or 0))
    return {'url': best['url'], 'ext': image_ext(best['url']),
            'width': int_or_none(best.get('width')), 'height': int_or_none(best.get('height')),
            'alt_urls': [c['url'] for c in cand if c is not best][:2], 'thumb': thumb['url'],
            'http_headers': {'Referer': 'https://www.instagram.com/'}}


def _patch_instagram():
    from yt_dlp.extractor import instagram as ig
    base = ig.InstagramBaseIE
    orig = base._extract_product
    if getattr(orig, '_vd_patched', False):
        return

    def _extract_product(self, product_info, video_id=None, get_comments=True):
        info = orig(self, product_info, video_id, get_comments)
        try:
            prod = product_info[0] if isinstance(product_info, list) else product_info
            items = traverse_obj(prod, ('carousel_media', ..., {dict})) or [prod]
            images = [_ig_image(m) for m in items if not m.get('video_versions') and m.get('media_type') != 2]
            images = [x for x in images if x]
            if not images:
                return info
            fields = {k: v for k, v in info.items() if k not in ('_type', 'entries', 'formats', 'thumbnails',
                                                                  'duration', '__post_extractor')}
            fields['title'] = (traverse_obj(prod, ('caption', 'text', {str})) or '').strip()[:100] or \
                f'{fields.get("channel") or "Instagram"} 的图片'
            gallery = gallery_info(fields, images)
            if info.get('_type') == 'playlist':
                videos = [e for e in info.get('entries') or [] if e.get('formats')]
                if not videos:
                    return gallery
                return {**info, 'entries': videos + [gallery]}
            return info if info.get('formats') and len(images) < len(items) else gallery
        except Exception:  # noqa: BLE001 - 取图片出错不影响原来的视频解析
            return info

    _extract_product._vd_patched = True
    base._extract_product = _extract_product
