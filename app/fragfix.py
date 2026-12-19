"""HLS / DASH 分片下载的修正（1-10：任务停在 98%～99%、重试也下不完）。

yt-dlp 的两个毛病（都只在几个线程一起下分片时出现）：
1. 每个线程拿到的是同一份状态的复制品，里面可能带着别的片的文件名（那一片早就合并、删掉了）；这一片一直下不下来时，
   去读那个已经不在的文件，报「No such file or directory: …-FragN」，整个任务失败。点重试从断点接着下，又在同一片上失败——
   永远停在 98%、99%。常见于网页里嗅探到的单个 m3u8（卡片上写「原画质」）：列表里最后几片服务器上根本没有
   （或者坏了、一直不给数据），浏览器播放时跳过去了看不出来。
2. 断点文件（.ytdl）里「合并到第几片」记错：别的线程每下完一片，进度回调就把同一个数字改成「下完了几片」，比真正合并到的多。
   暂停再继续、出错重试时从那里接着下，中间的几片就悄悄丢了，视频缺一段，还显示「下载完成」。

我们的做法（电脑版 core.DownloadManager._download、手机版 android_bridge.download 都按这个走）：
- 下每一片之前先清掉复制来的文件名；断点文件里写真正合并到的那一片（修掉上面两个毛病，不管有没有传 vd_frag）；
- 第一轮：哪一片重试完还下不下来就停下，不悄悄跳过——yt-dlp 默认会跳过，断网几分钟就会跳过一堆，
  「下载完成」的视频中间缺一大段，用户还不知道。服务器明确说没有的（404 / 410）试 3 次就停，不用等一分多钟；
  连上了却一直不给数据的试 5 次（超时从 10 秒到 20 秒，再到 30 秒）。有一片停下了，还没开始的片就不再下；
- 下载地址可能过期了（403 / 404 / 410）：先拿新地址再试。几片一起被拒绝、中间一片都没下成，就是过期了，不用等 10 次试完；
- 再来一轮（next_round）：前面记下的那几片再试几次，还是不行就跳过它们，把别的都下完。
  最多跳过 max(3, 1%) 片，再多就是地址过期之类的毛病，报错。首尾两片从来不跳；
- 断网、地址过期都不能怪这一片：跳过之前先把最近下成过的那一片再要一次（net）。连不上，就是断网、服务器整个出了毛病，
  记成 offline、停下来，哪一片都不跳过：电脑版和手机版等网络好了接着下。也被拒绝，就是地址过期了。
  以前只要别的片「下成了」就当网络是通的，可是已经在磁盘上、等着合并的片不用联网也算下成了：
  断网一分多钟，正在下的 8 片全被跳过，视频少了半分钟还显示「下载完成」（2026-12-12 复查发现，DASH 一定会碰到）；
- 跳过了多少记在 missing 里，下完后在卡片上告诉用户（note）。暂停、关掉软件再接着下也要记得（dump / load）；
- 头部单独放的 HLS（#EXT-X-MAP，fMP4）：yt-dlp 每次接着下都把头部重下、再合并一遍，断点也退回第 1 片；
  这时再断一次，前面的内容就整个重复一遍，还显示「下载完成」。已经合并过的片一律去掉（2026-12-12 复查发现）；
- 断点文件（.ytdl）没了、半成品（.part）还在：yt-dlp 从第 1 片重新下、接在后面，也是整个重复一遍。最常见的是下完改名时
  文件被杀毒软件占着：它先删了断点文件才改名，改名失败再来一次就重复了。出错时把断点补写回去；真的没有断点就清空了从头写。
"""
import logging
import math
import mmap
import os
import re
import threading
import urllib.parse

from . import fastdl

GONE_STATUS = (404, 410)
GONE_TRIES = 3              # 服务器说没有的片：试几次就停
STALL_RETRIES = 4           # 连上了却不给数据：再试几次（超时见 core/session.py 的 _FRAG_TIMEOUTS）
KNOWN_RETRIES = 2           # 上一轮已经下不下来的片：再试几次
KNOWN_DROPS = 4             # 同上，连接断开的：信号不稳时好的片也会断，多试两次才跳过
ASK_TIMEOUT = 10            # 看网络通不通时最多等几秒
DENIED_TRIES = 4            # 几片一起被拒绝（地址过期）时：每片试几次就停
_STALL_RE = re.compile(r'Read timed out|read operation timed out|Operation timed out', re.I)
_THIS_ONE = ('Giving up after', 'Did not get any data blocks')       # 这一片自己下不下来时 yt-dlp 报的错：重试完了 / 是空的
TOO_MANY = '服务器上缺了太多段视频，下不完整：地址可能过期了，重新解析（或回到网页重新找一次）后再试'
CHANGED = '服务器给的分片和上次的对不上：地址可能过期了，重新解析（或回到网页重新找一次）后再试'


class FragState:
    """一个任务里各分片的情况，通过 yt-dlp 的参数 vd_frag 传进来（没有这个参数时完全按 yt-dlp 原样）。
    分片用 (哪一路的文件名, 第几片) 表示：视频、音频分开下时两路的编号是重的"""

    def __init__(self):
        self._lock = threading.Lock()
        self.total = {}         # 哪一路 → 一共几片
        self.missing = {}       # 跳过了的片 → 'gone'（服务器说没有）/ 'bad'（一直下不下来）
        self.known = {}         # 前几轮下不下来的片：这一轮再不行就跳过
        self.dead = {}          # 这一轮下不下来的片
        self.over = False       # 要跳过的太多，不再试
        self.reconnect = None   # 只有探测也连不上才保存，内存中临时使用
        self.offline = False    # 这一轮是因为断网停下的，不怪哪一片
        self._tries = {}
        self._denied = set()    # 正在被服务器拒绝的片（有一片下成了就清空）
        self._alive = set()     # 这一轮刚重新拿到 m3u8 的（哪一路）
        self._fresh = set()     # 这一轮真的从网上下成过的（哪一路）
        self._good = {}         # 哪一路 → 最近真的从网上下成的那一片：(网址, 请求头)

    def next_round(self):
        """每次开始下载（包括出错后再来一次）之前调用"""
        with self._lock:
            if self.offline:
                self.known = {}     # 断过网：前面记下的也可能是断网害的，重新试
            else:
                self.known.update(self.dead)
            self.dead, self._tries, self._denied, self._alive, self._fresh = {}, {}, set(), set(), set()
            self.over = self.offline = False
            self.reconnect = None

    def can_skip(self):
        """刚才失败是不是因为某几片下不下来、而且还没试过跳过它们：是的话再来一轮就能下完"""
        with self._lock:
            return (not self.over and not self.offline and any(k not in self.known for k in self.dead)
                    and all(n > 1 for _s, n in self.dead))

    def dump(self):
        """跳过了哪几片，存进任务里；没有跳过的返回 None"""
        with self._lock:
            if not self.missing:
                return None
            return {'missing': [[s, n, why] for (s, n), why in self.missing.items()], 'total': dict(self.total)}

    def load(self, saved):
        if saved:
            self.missing = {(s, int(n)): why for s, n, why in saved.get('missing') or []}
            self.total = {s: int(n) for s, n in (saved.get('total') or {}).items()}

    def dead_text(self):
        return '、'.join(str(n) for _s, n in sorted(self.dead))

    def note(self, duration=0):
        """下完后告诉用户缺了多少；没有缺返回空"""
        with self._lock:
            missing, total = dict(self.missing), dict(self.total)
        if not missing:
            return ''
        per = {}
        for s, _n in missing:
            per[s] = per.get(s, 0) + 1
        count = max(per.values())           # 视频、音频各缺几段时，按多的那一路说
        sec = max((duration or 0) * k / total[s] if total.get(s) else 0 for s, k in per.items())
        span = f'（约 {max(1, round(sec))} 秒）' if 0 < sec < 90 else f'（约 {sec / 60:.0f} 分钟）' if sec else ''
        if all(v == 'gone' for v in missing.values()):
            return f'服务器上缺了 {count} 小段视频{span}，已跳过'
        return f'有 {count} 小段视频{span}一直下不下来，已跳过；想要完整的可以过会儿重新下载'

    # ---- 下面几个由补丁在下载线程里调用

    def seen(self, stream, total):
        with self._lock:
            self.total[stream] = max(self.total.get(stream, 0), total or 0)

    def alive(self, stream):
        with self._lock:
            self._alive.add(stream)

    def sample(self, stream, url, headers):
        """还没有真的下成过哪一片时，拿这个地址来看网络通不通"""
        with self._lock:
            self._good.setdefault(stream, (url, headers))

    def done(self, key, url='', headers=None):
        """下成了一片。没给网址 = 本来就在磁盘上、没有联网：说明不了网络是通的"""
        with self._lock:
            self.missing.pop(key, None)
            if url:
                self._denied.clear()
                self._fresh.add(key[0])
                self._good[key[0]] = (url, headers)

    def stopping(self, key):
        """这一轮已经有片停下来了（马上要报错）：还没开始的片不用再下"""
        with self._lock:
            return bool(self.dead or self.over or self.offline) and key not in self._tries

    def retries(self, key, err, default):
        """这一片的连接出错（超时、断开、服务器出错）后一共再试几次"""
        if self.offline:
            return 0                # 别的片已经看出来断网了：不用再等，交给外面等网络
        stall = _STALL_RE.search(str(err))
        if key in self.known:
            return min(default, KNOWN_RETRIES if stall else KNOWN_DROPS)
        return min(default, STALL_RETRIES) if stall else default

    def net(self, stream, ask, status=0):
        """这一片下不下来，别的片呢：'ok' 下得到 / 'refused' 也被拒绝（地址过期了）/ 'down' 连不上（断网）。
        ask(网址, 请求头)：把以前下成过的一片再要一次，也返回这三种；status：服务器是怎么拒绝这一片的（0 = 没有回应）"""
        with self._lock:
            if self.offline:
                return 'down'
            if status and stream in self._fresh:
                return 'ok'             # 服务器有回应，这一轮别的片也下成了
            good, again = self._good.get(stream), stream in self._alive
        r = ask(*good) if good else 'down'
        if r == 'disconnected':
            if not status:      # 服务器明确答复过 4xx 时，不能当成断网一直等
                with self._lock:
                    self.reconnect = good
            return 'down'
        # 刚重新拿到的 m3u8 里还有这一片、服务器说没有：真的没有。旧地址不给很正常（每次拿 m3u8 地址都会变的网站）
        return 'ok' if r == 'refused' and status in GONE_STATUS and again else r

    def refused(self, key, status, retries):
        """服务器拒绝了这一片（4xx）。返回：None = 接着重试；'stop' = 不再试、报错；'check' = 该跳过了，先看看别的片（failed）"""
        with self._lock:
            k = self._tries[key] = self._tries.get(key, 0) + 1
            if status == 429:               # 请求太频繁：片是有的，不能跳
                return 'stop' if k > retries else None
            gone = status in GONE_STATUS
            if key in self.known:
                return 'check' if k >= KNOWN_RETRIES else None
            self._denied.add(key)
            # 几片一起被拒绝：地址过期了。这一轮已经有片停下了也一样（马上就要报错、换新地址），晚开始的这一片不用试满 10 次
            expired = k >= DENIED_TRIES and (len(self._denied) >= 2 or bool(self.dead))
            if not expired and ((k < GONE_TRIES) if gone else (k <= retries)):
                return None
            self.dead[key] = 'gone' if gone else 'bad'
            return 'stop'

    def failed(self, key, net, why='bad'):
        """这一片试完了还是不行。net：别的片怎么样（上面的 net）。返回 'stop' / 'skip' / 'many'（要跳过的太多）"""
        with self._lock:
            if net == 'down':
                self.offline = True
                return 'stop'
            if net == 'ok' and key in self.known:
                return self._skip(key, why)
            self.dead[key] = why
            return 'stop'

    def _skip(self, key, why):
        stream, n = key
        if n <= 1 or n >= self.total.get(stream, 0):
            self.dead[key] = why
            return 'stop'
        self.missing[key] = why
        if sum(1 for s, _n in self.missing if s == stream) > max(3, math.ceil(self.total.get(stream, 0) * 0.01)):
            self.over = True
            return 'many'
        return 'skip'


_now = threading.local()        # 这个线程正在下哪一片：(FragState, (哪一路, 第几片))


def requesting_fragment():
    return getattr(_now, 'frag', None) is not None


def strip_id3(path):
    """HLS 里单独放的 AAC 声音（packed audio，YouTube 的 HLS 就是）每一片开头都有一个 ID3 标签，拼成一个文件后夹在中间。
    ffmpeg 会跳过去；安卓系统读到第二个标签就当成文件结束了，声音只剩最前面几秒。把标签都去掉，返回去掉了几个。"""
    def after(d, i):
        """d[i:] 是 ID3 标签、后面紧跟着声音（或者又一个标签、文件结尾）时，返回标签后面的位置，不是就返回 0"""
        h = d[i:i + 10]
        if len(h) < 10 or h[:3] != b'ID3' or h[3] not in (2, 3, 4) or any(x & 0x80 for x in h[6:]):
            return 0
        end = i + 10 + (h[6] << 21 | h[7] << 14 | h[8] << 7 | h[9]) + (10 if h[5] & 0x10 else 0)
        n = d[end:end + 3]
        ok = not n or n == b'ID3' or (len(n) > 1 and n[0] == 0xFF and n[1] & 0xE0 == 0xE0) or n[:2] == b'\x0b\x77'
        return end if ok else 0

    tmp, count = path + '.noid3', 0
    with open(path, 'rb') as f:
        if f.read(3) != b'ID3':
            return 0
        with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as d, open(tmp, 'wb') as out:
            at = i = 0              # at：还没写出去的从哪开始；i：从哪接着找
            while True:
                i = d.find(b'ID3', i)
                if i < 0:
                    break
                end = after(d, i)
                if not end:
                    i += 3
                    continue
                out.write(d[at:i])
                at = i = end
                count += 1
            while at < len(d):
                out.write(d[at:at + (4 << 20)])
                at += 4 << 20
    if count:
        os.replace(tmp, path)
    else:
        os.remove(tmp)
    return count


def probe(ydl, url, headers):
    """再要一次原来能拿到的分片。网站忙或返回网页时也不跳片，但不能算作断网。"""
    from yt_dlp.networking import Request
    from yt_dlp.networking.exceptions import HTTPError, ProxyError, SSLError, TransportError
    try:
        with ydl.urlopen(Request(url, headers=dict(headers or {}), extensions={'timeout': ASK_TIMEOUT})) as r:
            got = r.read(512)
            return 'ok' if got and not fastdl.is_page(got) else 'down'
    except HTTPError as exc:
        return 'refused' if exc.status < 500 and exc.status != 429 else 'down'
    except (SSLError, ProxyError) as exc:
        logging.getLogger(__name__).info('分片网络探测失败：%s', type(exc).__name__)
    except (TransportError, ConnectionError, TimeoutError):
        return 'disconnected'
    except Exception as exc:
        logging.getLogger(__name__).info('分片网络探测失败：%s', type(exc).__name__)
    return 'down'


PRIVATE_KEY = 'This video is DRM protected (EXT-X-KEY without METHOD)'


def private_key(manifest):
    """播放列表里的密钥行不是标准写法（#EXT-X-KEY 里没有 METHOD=）：网站自己的加密，按通用办法解不开。
    yt-dlp 读到这种行直接出错（KeyError: 'METHOD'），界面上只剩一句「失败：'METHOD'」"""
    return any(not re.search(r'(?:^|[:,\s])METHOD=', line[10:]) for line in (manifest or '').splitlines()
               if line.startswith('#EXT-X-KEY'))


def install(target):
    """给 yt-dlp 的分片下载器打补丁（整个程序只打一次；更新过的 yt-dlp 内核也一样）"""
    from yt_dlp.downloader import fragment
    from yt_dlp.downloader.fragment import FragmentFD
    from yt_dlp.networking.exceptions import HTTPError
    from yt_dlp.utils import DownloadError
    # 每次仅安装一个入口，不能因为另一个被新版内核改名而一起失效。
    if target == 'part':
        one = FragmentFD._download_fragment
    elif target == 'append':
        whole = FragmentFD.download_and_append_fragments
    elif target == 'retry':
        report_retry = fragment.HttpQuietDownloader.report_retry
    elif target == 'marker':
        write_ytdl = FragmentFD._write_ytdl_file
    elif target == 'manifest':
        from yt_dlp.downloader.hls import HlsFD
        readable = HlsFD.can_download

    def state_of(fd, info_dict):
        s = (getattr(fd, 'params', None) or {}).get('vd_frag')
        return s if isinstance(s, FragState) and not (info_dict or {}).get('is_live') else None    # 直播缺片很正常，照旧

    def is_page(name):
        try:
            with open(name, 'rb') as f:
                return fastdl.is_page(f.read(512))
        except OSError:
            return False

    def _report_retry(self, err, count, retries, *args, **kw):
        cur = getattr(_now, 'frag', None)
        if cur:
            retries = cur[0].retries(cur[1], err, retries)
        return report_retry(self, err, count, retries, *args, **kw)

    def _download_fragment(self, ctx, frag_url, info_dict, headers=None, request_data=None):
        ctx.pop('fragment_filename_sanitized', None)
        state = state_of(self, info_dict)
        if state is None:
            return one(self, ctx, frag_url, info_dict, headers, request_data)
        n = ctx.get('fragment_index') or 0
        key = (str(ctx.get('filename') or ''), n)
        if state.stopping(key):
            raise DownloadError(f'unable to download video data: 前面有分片下不下来（分片 {n} 没有下）')
        name = f'{ctx["tmpfilename"]}-Frag{n}'
        had = os.path.isfile(name)          # 上次就下好了、还没合并：yt-dlp 不联网，直接算下成了
        _now.frag = (state, key)

        def others(status=0):
            return state.net(key[0], lambda *good: probe(self.ydl, *good), status)
        try:
            ok = one(self, ctx, frag_url, info_dict, headers, request_data)
        except HTTPError as e:
            err, status = e, getattr(e, 'status', 0)
            act = state.refused(key, status, self.params.get('fragment_retries') or 0)
            if act is None:
                raise                       # yt-dlp 等一会儿再试这一片
            if act == 'check':
                act = state.failed(key, others(status), 'gone' if status in GONE_STATUS else 'bad')
        except DownloadError as e:
            if not any(x in str(e) for x in _THIS_ONE):
                raise                       # 磁盘写不进去之类，和这一片没关系
            err, act = e, state.failed(key, others())
        else:
            if not ok or had:
                if ok:
                    state.done(key)
                return ok
            if not is_page(name):
                state.done(key, frag_url, headers or info_dict.get('http_headers'))
                return ok
            # 给的是网页：连上了要登录的公共 Wi-Fi（每一片都成了登录网页），或者缺的片给的是「找不到」的网页、不是 404。混进去视频就坏了
            ctx.pop('fragment_filename_sanitized', None)        # 不然 yt-dlp 接着去读它
            self.try_remove(name)
            err, act = DownloadError(fastdl.PAGE_TEXT), state.failed(key, others())
        finally:
            _now.frag = None
        if act == 'skip':
            # 没有文件：yt-dlp 会写一行「Skipping fragment」，接着下后面的。下了一半的这一片不留着
            for p in (name, self.temp_name(name)):
                self.try_remove(p)
            return False
        # 用 DownloadError 停下来：yt-dlp 自己「重试完了」时会先关掉半成品文件，前面还在写的片就跟着出错
        text = f'unable to download video data: {re.sub(r"^ERROR:\s*", "", str(err))}（分片 {n}）'
        if act == 'many' and getattr(err, 'status', 0) != 403:      # 403 按「服务器拒绝访问」提示（可能是没登录）
            text = f'{TOO_MANY}：{text}'
        raise DownloadError(text) from err

    def download_and_append_fragments(self, ctx, fragments, info_dict, *, is_fatal=(lambda idx: False), **kw):
        state, merged, head = state_of(self, info_dict), ctx.get('fragment_index') or 0, 0
        if merged:
            ctx['vd_merged'] = merged
            if isinstance(fragments, list):
                left = [f for f in fragments if (f.get('frag_index') or 0) > merged]
                head, fragments = len(fragments) - len(left), left          # 头部（#EXT-X-MAP）不再来一遍
        elif not ctx.get('live') and os.path.isfile(ctx['tmpfilename']) and os.path.getsize(ctx['tmpfilename']):
            ctx['dest_stream'].truncate(0)          # 有内容，却不知道合并到第几片了：从头写，不能接在后面
        if state is not None:
            stream = str(ctx.get('filename') or '')
            state.seen(stream, ctx.get('total_frags'))
            if ctx.get('total_frags') is not None and ctx['total_frags'] + head < merged:       # total_frags 里不算头部那一片
                # 接着下时，新的 m3u8 里的片比已经下好的还少（地址过期后换成了一小段提示视频）：yt-dlp 会当成下完了，存下来半截视频
                ctx['dest_stream'].close()
                raise DownloadError(f'unable to download video data: {CHANGED}')
            first = info_dict.get('fragments')
            if 'Hls' in type(self).__name__:
                url = info_dict.get('url') or ''
                if not info_dict.get('hls_media_playlist_data'):
                    state.alive(stream)     # m3u8 是刚刚重新拿到的
            else:
                url = isinstance(first, list) and first and (
                    first[0].get('url') or urllib.parse.urljoin(info_dict.get('fragment_base_url') or '', first[0].get('path') or '')) or ''
            if url.startswith('http'):
                state.sample(stream, url, info_dict.get('http_headers'))
            # 除了决定跳过的，哪一片下不下来都算失败、停下来（不悄悄跳过）
            is_fatal = (lambda idx: (stream, idx + 1) not in state.missing)
        pack = kw.pop('pack_func', None) or (lambda content, idx: content)

        def pack_func(content, idx):
            ctx['vd_merged'] = idx          # 马上要合并这一片：断点文件里记的就是它
            return pack(content, idx)
        try:
            return whole(self, ctx, fragments, info_dict, is_fatal=is_fatal, pack_func=pack_func, **kw)
        except BaseException:
            # 出错时 yt-dlp 有时不关半成品文件（.part）：句柄留在本进程里，下一次下完改名时自己占着自己的文件（WinError 32）。
            # 到这里线程池已经结束了，没有别的线程在写它
            try:
                ctx['dest_stream'].close()
                if ctx.get('vd_merged') and os.path.isfile(ctx['tmpfilename']) and not os.path.isfile(self.ytdl_filename(ctx['filename'])):
                    self._write_ytdl_file(ctx)      # 下完了、改名失败（文件被占着）：断点文件已经删了，补上，再来一次直接改名
            except Exception as fallback:  # noqa: BLE001
                logging.getLogger(__name__).info('改名失败后补存分片进度失败：%s', type(fallback).__name__)
            raise


    def can_download(manifest, *args, **kw):
        """拿到的不是 m3u8，是公共 Wi-Fi 的登录网页、地址过期后给的网页：yt-dlp 把网页的每一行当成一片；
        已经下了几十片、接着下的时候，它觉得后面没有了，把半截视频当成下完了"""
        if '#EXT' not in manifest:
            raise DownloadError(f'unable to download video data: {fastdl.PAGE_TEXT}') from fastdl.DownloadFailed(fastdl.PAGE_TEXT)
        if private_key(manifest):
            raise DownloadError(PRIVATE_KEY)
        return readable(manifest, *args, **kw)

    def _write_ytdl_file(self, ctx):
        n = ctx.get('vd_merged')            # ctx['fragment_index'] 会被别的线程的进度回调改成「下完了几片」
        return write_ytdl(self, ctx if n is None else dict(ctx, fragment_index=n))

    if target == 'manifest':
        HlsFD.can_download = staticmethod(can_download)
    elif target == 'marker':
        FragmentFD._write_ytdl_file = _write_ytdl_file
    elif target == 'retry':
        fragment.HttpQuietDownloader.report_retry = _report_retry
    elif target == 'part':
        FragmentFD._download_fragment = _download_fragment
    elif target == 'append':
        FragmentFD.download_and_append_fragments = download_and_append_fragments
