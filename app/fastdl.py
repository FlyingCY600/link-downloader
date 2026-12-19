"""通用加速下载：多连接分段下载 + 测速看门狗。

- 服务器支持断点续传（Range）时，把文件切成小块，用几个连接同时下载；
  每块都是一次新请求，也顺便绕开「单个连接越下越慢」的限速。
- 某个连接持续太慢（看门狗）：丢掉这条连接，从断点重新请求，并换到下一个候选地址。
- 有多个候选地址（如 B站 的官方 CDN 节点）时，先花一两秒测速，挑最快的用。
- 服务器不支持 Range 时退回普通单连接下载。

网络请求统一走传入的 urlopen(url, headers) —— 安卓/电脑版都传 yt-dlp 的 ydl.urlopen，
这样代理、Cookie、证书等设置和解析时完全一致。
"""
import collections
import errno
import hashlib
import json
import os
import re
import sys
import queue
import weakref
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import suppress
from urllib.parse import urlsplit

from . import fsutil

KB = 1024
MB = 1024 * KB
RETRY_STEP = 0.5            # 一条连接断了：第几次连着断，就隔几个这么多秒再连（最多 6 个）
GOT_SOME = 16 * KB          # 一条连接断之前至少收到这么多，才算有进展（每次只给几个字节就断的，不能一直试下去）


class Cancelled(Exception):
    pass


class DownloadFailed(Exception):
    pass


class ChangedPart(Exception):
    """临时文件不能安全接管，需保留旧件并由用户决定是否重下。"""


class ChangedStream(Exception):
    """实测档位与下载地址不符，仅可刷新同档链接。"""


class Broken(DownloadFailed):
    """连上了，可是数据没给完就断了，一直这样。等一会儿再试可能就好了"""


class RangeUnsupported(DownloadFailed):
    """探测时说支持分段，真下载时却不按分段给（返回 200 和整个文件）：调用方可以改用单连接下载"""


def _status(resp):
    return getattr(resp, 'status', None) or getattr(resp, 'code', None) or 200


def _header(resp, name):
    h = getattr(resp, 'headers', None)
    return (h.get(name) if h is not None else None) or ''


# 公共 Wi-Fi 没登录时，http:// 的地址不管要什么都给登录网页：存成视频放不了，还会把下了一半的文件盖掉
PAGE_TEXT = '收到的是一个网页，不是要下载的文件：公共 Wi-Fi 要先在浏览器里登录；不是的话，重新解析后再试'
_PAGE_RE = re.compile(rb'(?:\xef\xbb\xbf)?\s*<(?:!doctype\s+html|html|head|body|script|meta)\b', re.I)


def is_page(head):
    """开头这些字节是不是一个网页"""
    return bool(_PAGE_RE.match(head))


def maybe_page(resp):
    """从类型看可能是网页：写着网页，或者没写。写着网页、内容不是的也有（有的网站用程序输出视频，忘了改类型），所以还要看内容"""
    kind = _header(resp, 'Content-Type').lower()
    return not kind or 'html' in kind


def got_page(resp):
    """服务器给的是不是网页"""
    return maybe_page(resp) and is_page(resp.read(512))


def cancellable(work, is_cancelled, drop=None):
    """做一件可能要等很久的事（连服务器、重新解析），返回它的结果。点了取消马上抛 Cancelled，不等它做完；
    drop(结果)：取消以后它才做完的，把结果收拾掉"""
    box, ready, left = [], threading.Event(), threading.Event()

    def clean():
        if drop and box and not isinstance(box[0], BaseException):
            drop(box[0])

    def run():
        try:
            box.append(work())
        except BaseException as e:  # noqa: BLE001 - 交给等着的那边
            box.append(e)
        ready.set()
        if left.is_set():
            clean()
    threading.Thread(target=run, daemon=True, name='fastdl-wait').start()
    while not ready.wait(0.1):
        if is_cancelled and is_cancelled():
            left.set()
            if ready.is_set():
                clean()
            raise Cancelled()
    r = box.pop()
    if not isinstance(r, BaseException):
        return r
    try:
        raise r
    finally:
        del r


class InterruptibleResponse:
    """只让后台线程接触网络，文件、进度和清理仍由下载线程负责。
    一个响应复用一个读线程。取消时不跨线程 close（它也可能等待读锁）。
    """

    def __init__(self, response, stopped):
        self._response = response
        self._stopped = stopped
        self._requests = queue.SimpleQueue()
        self._finish = weakref.finalize(self, self._requests.put, None)
        threading.Thread(target=self._reader, args=(response, self._requests),
                         name='download-read', daemon=True).start()

    @staticmethod
    def _reader(response, requests):
        try:
            while (job := requests.get()) is not None:
                size, result = job
                try:
                    result.put(response.read(size))
                except BaseException as e:
                    result.put(e)
                    return
        finally:
            response.close()

    def read(self, size=None):
        if not self._finish.alive:
            raise ValueError('响应已关闭')
        result = queue.SimpleQueue()
        self._requests.put((size, result))
        while not self._stopped():
            try:
                data = result.get(timeout=0.1)
            except queue.Empty:
                continue
            if isinstance(data, BaseException):
                self.close()  # 读线程已经退出，再次读取应立即报错
                raise data
            return data
        self.close()
        raise Cancelled()

    def close(self):
        self._finish()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def __getattr__(self, name):
        return getattr(self._response, name)


def _open_response(urlopen, url, headers):
    try:
        return urlopen(url, headers)
    except Exception as e:
        # urllib 和 yt-dlp 都把 HTTP 错误正文交给调用者。这里只需要错误状态，
        # 在发起请求的线程关闭，以便取消后才到的错误、探测和测速也不留连接。
        if _http_code(e) is not None and hasattr(e, 'close'):
            with suppress(Exception):
                e.close()
        raise


def connect(urlopen, url, headers, is_cancelled):
    """urlopen(url, headers)，但是能马上取消：连着网却没有回应时（Wi-Fi 上不了网、VPN 卡住）要等满 20 秒，
    好几个候选地址一个个试就是一两分钟，这期间点「取消」「暂停」也得有反应"""
    return cancellable(lambda: _open_response(urlopen, url, headers), is_cancelled, lambda r: r.close())


_CONTENT_RANGE = re.compile(r'bytes\s+(\d+)-(\d+)/(\d+|\*)', re.I)


def _check_range(resp, start, total):
    """206 回来的是不是要的那一段：起点和文件总大小都要对上，不然写进去的是别的位置（大小对、内容错）。
    没有 Content-Range 或格式看不懂时不拦（个别服务器不规范）。"""
    m = _CONTENT_RANGE.search(_header(resp, 'Content-Range'))
    if not m:
        return
    if int(m.group(1)) != start or (m.group(3) != '*' and total and int(m.group(3)) != total):
        raise DownloadFailed(f'服务器返回的分段位置不对（要 {start} 起，给的是 {m.group(0)}）')


def _http_code(err):
    for attr in ('status', 'code'):
        v = getattr(err, attr, None)
        if isinstance(v, int):
            return v
    resp = getattr(err, 'response', None)
    return getattr(resp, 'status', None) if resp is not None else None


# ---------------------------------------------------------------- 候选地址测速

def rank_urls(urls, headers, urlopen, probe_bytes=MB, timeout=4.0, is_cancelled=None, known=None):
    """并行请求每个地址的前 probe_bytes 字节，按实测速度从快到慢排序（失败的排最后）。
    known：{主机: 速度}，测到的记在里面；主机都测过的直接按它排（同一个视频的画面和声音在同一批节点上，不用测两遍）。"""
    urls = list(dict.fromkeys(u for u in urls if u))
    if len(urls) <= 1:
        return urls
    hosts = [urlsplit(u).hostname for u in urls]
    if known and all(h in known for h in hosts):
        return [urls[i] for i in sorted(range(len(urls)), key=lambda i: -known[hosts[i]])]
    enough = threading.Event()

    def probe(url):
        h = dict(headers or {})
        h['Range'] = f'bytes=0-{probe_bytes - 1}'
        t0 = time.monotonic()
        got = 0
        try:
            resp = _open_response(urlopen, url, h)
            try:
                while got < probe_bytes and time.monotonic() - t0 < timeout and not enough.is_set():
                    if is_cancelled and is_cancelled():
                        break
                    block = resp.read(64 * KB)
                    if not block:
                        break
                    got += len(block)
            finally:
                resp.close()
        except Exception:  # noqa: BLE001 - 测速失败的地址直接排到最后
            return -1.0
        return got / max(time.monotonic() - t0, 1e-3)

    # 总时限：连不上的节点会一直卡到网络超时（20 秒），不等它，直接当作最慢。有一个测完了，别的最多再等一样久：
    # 到那时还没测完的肯定慢得多（以前只要有一个节点连不上，每次下载前都干等 5.5 秒）
    pool = ThreadPoolExecutor(max_workers=min(6, len(urls)))
    futures = [pool.submit(probe, u) for u in urls]
    t0 = time.monotonic()
    end, left = t0 + timeout + 1.5, set(futures)
    while left and time.monotonic() < end:
        done, left = wait(left, timeout=max(0.0, end - time.monotonic()), return_when=FIRST_COMPLETED)
        if any(f.result() > 0 for f in done):
            now = time.monotonic()
            end = min(end, now + max(0.5, now - t0))
    enough.set()
    pool.shutdown(wait=False, cancel_futures=True)
    speeds = [f.result() if f.done() and not f.cancelled() else -1.0 for f in futures]
    if known is not None:
        known.update((h, max(v, known.get(h, v))) for h, v in zip(hosts, speeds))
    order = sorted(range(len(urls)), key=lambda i: -speeds[i])
    return [urls[i] for i in order]


# ---------------------------------------------------------------- 分段下载
#
# 和 AB Download Manager、我们自己的 Go 网盘引擎（pan/internal/engine/download.go）同一套做法：
# - 开始时按连接数把文件平均分成几段，每条连接负责一段；
# - 一条连接下完自己那段，就把别人剩下最多的那段从中间劈开、接走后一半（动态拆分），所有连接一直忙到最后；
# - 收尾时如果某条连接明显拖后腿（速度不到平均的 1/4，或者 2 秒没数据），空闲的连接把它剩下的整个接过来；
# - 某条连接一直很慢（看门狗）：断开、从断点换下一个候选地址重连（B站 PCDN → 官方节点）；
# - 某条连接卡死（连着，但是没有数据了；代理不稳时很常见）：几秒后就另开一条接着下它剩的，不等网络超时。
#   以前要等满 20 秒：几条连接一起卡死时，进度条窜一截、停 20 秒、再窜一截（2026-12 有人在评论里问）；
# - 进度（还没下完的各段）写进 state_path，暂停 / 出错后再下，只补没下完的部分（断点续传）。

_WAIT = object()
STEAL_MIN_AGE = 3.0         # 一条连接下了这么久以后才判断它是不是拖后腿
STEAL_IDLE = 2.0            # 这么久没收到数据算卡住
STEAL_MIN_BYTES = 64 * KB
STALL = 4.0                 # 下着下着没有数据了：等这么久就换一条连接
STALL_FIRST = 8.0           # 刚连上、还没收到过数据的多等一会儿（走代理时几秒才有回应很正常）；换了还没有，每次再多等一倍
STALL_MAX = 20.0
FRONT_CHUNK = 8 * MB        # 不能用稀疏文件的磁盘（U 盘、移动硬盘常用的 exFAT）：每段这么大，从前往后领


class _Seg:
    """文件里 [start, end) 这一段，前 done 个字节已经写进文件。writing：正在写的数据的结束位置（拆分要从它之后劈）。
    want：正在等服务器给多少字节；patience：还没收到过数据时最多等几秒；by：负责它的连接"""
    __slots__ = ('start', 'end', 'done', 'writing', 'busy', 'fetch_start', 'recv', 'last_recv', 'want', 'patience', 'by')

    def __init__(self, start, end, done=0):
        self.start, self.end, self.done = start, end, done
        self.writing = 0
        self.busy = False
        self.fetch_start = 0.0
        self.recv = 0
        self.last_recv = 0.0
        self.want = 0
        self.patience = STALL_FIRST
        self.by = None

    def pos(self):
        return self.start + self.done

    def remaining(self):
        return self.end - self.pos()

    def splittable(self):
        return self.end - max(self.pos(), self.writing)

    def stuck(self, now):
        """连着，但是等得太久了。一块数据要收完才算收到，网速很慢时一块本来就要好几秒：等到平常的 4 倍才算"""
        if not self.busy or not self.fetch_start or self.writing:
            return False
        limit = self.patience
        if self.recv:
            limit = max(STALL, 4 * self.want * max(self.last_recv - self.fetch_start, 0.001) / self.recv)
        return now - self.last_recv >= limit


class _Conn:
    """一条连接（一个线程）。dropped：卡死了，不等它了；file：它打开的文件，url_i：在用第几个地址"""
    __slots__ = ('url_i', 'file', 'dropped')

    def __init__(self, url_i):
        self.url_i, self.file, self.dropped = url_i, None, False


class _Slow(Exception):
    """看门狗：这条连接太慢，换线路"""


def _set_sparse(f):
    """把文件标成「稀疏」：先撑到完整大小、再往后面写时，不用把中间全填上零（不然大文件一开始要等很久，机械硬盘尤其明显）。
    返回能不能随便往后写。手机（Linux）的文件系统本来就这样；Windows 只有 NTFS 行，U 盘、移动硬盘常用的 exFAT 不行。"""
    if sys.platform != 'win32':
        return True
    import ctypes
    import msvcrt
    from ctypes import wintypes
    k32 = ctypes.WinDLL('kernel32')
    k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID,
                                    wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    n = wintypes.DWORD()
    return bool(k32.DeviceIoControl(msvcrt.get_osfhandle(f.fileno()), 0x900C4, None, 0, None, 0, ctypes.byref(n), None))


def _strong_tag(resp):
    tag = _header(resp, 'ETag').strip()
    return tag if len(tag) >= 2 and tag.startswith('"') and tag.endswith('"') else ''


_MD5_TAG = re.compile(r'"[0-9A-Fa-f]{32}"')


def _same_tag(a, b):
    """同一个文件放在几家云存储上时（B站 的阿里、腾讯、华为节点），ETag 都是内容的 MD5，只是大小写不同。
    两边都是 32 位十六进制时不分大小写，其余的标记一字不差才算相同。"""
    return a == b or bool(_MD5_TAG.fullmatch(a or '') and _MD5_TAG.fullmatch(b or '') and a.lower() == b.lower())


def park_partial(path, state):
    """不确定是否同一份资源，保留旧文件和它的进度，不覆盖已有备份。"""
    suffix = '.old-' + uuid.uuid4().hex
    for p in (path, state, state + '.tmp'):
        if os.path.lexists(p):
            if not os.path.isfile(p) or os.path.islink(p):
                raise DownloadFailed('临时路径已被占用')
            os.rename(p, p + suffix)


def part_identity(path):
    s = os.fstat(path.fileno()) if hasattr(path, 'fileno') else os.stat(path, follow_symlinks=False)
    return [s.st_dev, s.st_ino] if s.st_ino and s.st_nlink == 1 else None


class FastDownloader:
    def __init__(self, urls, headers, path, urlopen, on_progress=None, is_cancelled=None,
                 connections=4, chunk_size=4 * MB, slow_bps=150 * KB, slow_window=8.0, total_hint=0,
                 state_path=None, min_split=1 * MB, max_request=0, adopt_partial=False, spread=0, on_stall=None, resource=None, expected_digest=None,
                 bind_part=False, restored=False, expected_size=None, on_verify=None):
        self.urls = list(dict.fromkeys(u for u in urls if u))
        self.headers = {k: v for k, v in (headers or {}).items() if k.lower() not in ('range', 'cookie')}
        if not any(k.lower() == 'accept-encoding' for k in self.headers):
            # 不要压缩：分段的位置是按原始文件算的，压缩过的内容对不上（yt-dlp 自己的下载器也是这样）
            self.headers['Accept-Encoding'] = 'identity'
        self.path = path
        self.urlopen = urlopen
        self.on_progress = on_progress
        self.on_stall = on_stall        # 所有连接都没有数据、正在重新连接时叫一次：界面上说一声，不然像是软件卡住了
        self.is_cancelled = is_cancelled or (lambda: False)
        self.connections = max(1, int(connections or 1))
        self.min_split = max(256 * KB, int(min_split or chunk_size or MB))     # 开始分段时每段至少这么大
        self.split_min = 256 * KB       # 收尾时还能再劈的最小粒度：剩下不到 2 × 256KB 的段不再劈
        self.slow_bps = slow_bps
        self.slow_window = slow_window
        self.state_path = state_path
        self.max_request = int(max_request or 0)       # 每次请求最多要这么多字节（0 = 不限；YouTube 一次要太多会被限速）
        # 地址里的签名会变，不把它写进进度文件。能拿到视频和流编号时优先用它们。
        self.resource = hashlib.sha256(json.dumps(resource, sort_keys=True).encode()).hexdigest() if resource else ''
        self.expected_digest = expected_digest   # 安装包由调用方在完成后核对整个文件
        self.bind_part, self.restored = bind_part, restored
        self.part_id = None
        self.on_verify = on_verify
        self.expected_size = expected_size  # 只传已由同档实际响应核实的精确大小
        self.etag = ''
        self.adopt_partial = adopt_partial
        # 各连接从前几个候选地址轮流开始（0 = 全部候选地址轮流；1 = 都从第一个开始，适合已经测速排好序的地址）
        self.spread = int(spread or 0)
        self.total = int(total_hint or 0)
        self.done = 0
        self.fetched = 0                # 这一次 run() 实际从网上收到的字节（不算续传前已有的）
        self.switches = 0               # 看门狗换线次数（日志用）
        self.steals = 0                 # 动态拆分 / 接管次数（日志用）
        self.stalls = 0                 # 卡死了、换掉的连接数（日志用）
        self._lock = threading.Lock()
        self._samples = collections.deque()   # (时间, 累计字节) 用来算速度
        self._last_report = 0.0
        self._last_save = 0.0
        self._error = None
        self._segs = []
        self._fatal = None
        self._alive = 0
        self._live = 0                  # 正在干活的连接（不算卡死了、不等它的）
        self._zombies = 0               # 不等它了、但是还没醒过来的连接
        self._idle = threading.Event()  # 干活的连接都结束了
        self._written = threading.Event()  # 最后一块已写完，叫醒等着领活的连接
        self._last_data = 0.0
        self._run_start = 0.0
        self._run_done = 0

    # ---------------------------------------------------------- 公共
    def check_part(self, file=None, create=False):
        if not self.bind_part:
            return
        try:
            if create:
                self.part_id = part_identity(file)
            if (self.part_id and not os.path.islink(self.path) and self.part_id == part_identity(self.path)
                    and (file is None or self.part_id == part_identity(file))):
                return
        except OSError:
            pass
        raise ChangedPart('临时文件已变动，已停止写入')

    def run(self):
        if not self.urls:
            raise DownloadFailed('没有可用的下载地址')
        info = self._probe()
        if info and info['ranges'] and info['total'] > 0:
            self.total = info['total']
            self._ranged(info['url'])
        else:
            if (self.bind_part or self.restored) and os.path.lexists(self.path):
                raise ChangedPart('服务器暂不支持续传，已保留进度')
            self._single()
        self._report(force=True)
        self.check_part()
        return self.path

    # ---------------------------------------------------------- 探测
    def _probe(self):
        """用 Range: bytes=0-0 问服务器：文件多大、能不能断点续传；顺便拿到跳转后的真实地址。"""
        for i, url in enumerate(self.urls):
            h = dict(self.headers, Range='bytes=0-0')
            try:
                resp = connect(self.urlopen, url, h, self.is_cancelled)
            except Cancelled:
                raise
            except Exception as e:  # noqa: BLE001
                self._error = e
                continue
            try:
                code = _status(resp)
                cr = _header(resp, 'Content-Range')
                m = re.search(r'/(\d+)', cr)
                final = getattr(resp, 'url', None) or url
                if self.expected_size and (int(m[1]) if m else int(_header(resp, 'Content-Length') or 0)) != self.expected_size:
                    self._error = ChangedStream('返回的文件大小与所选画质不符')
                    continue
                if code == 206 and m and maybe_page(resp) and self._is_page(final):
                    self._error = DownloadFailed(PAGE_TEXT)
                    continue
                if code == 206 and m:
                    # 能用的地址放最前面；有跳转（如抖音播放接口 → CDN）时直接用跳转后的地址，省掉每块一次跳转
                    self.urls.pop(i)
                    self.urls[:0] = [final] if final == url else [final, url]
                    self.etag = _strong_tag(resp)
                    return {'ranges': True, 'total': int(m.group(1)), 'url': final}
                if maybe_page(resp):
                    # 收到响应头后，识别登录网页用的前 512 字节也可能一直不来。
                    resp = InterruptibleResponse(resp, self.is_cancelled)
                    if is_page(resp.read(512)):
                        self._error = DownloadFailed(PAGE_TEXT)
                        continue
                return {'ranges': False, 'total': int(_header(resp, 'Content-Length') or 0), 'url': final}
            except Cancelled:
                raise
            except Exception as e:  # noqa: BLE001 - 正好在这时候断开
                self._error = e
            finally:
                resp.close()
        if self._error:
            raise self._error
        return None

    def _is_page(self, url):
        """登录网页放在支持分段的服务器上（nginx 的静态网页）：只要一个字节看不出来，再要开头一小段。
        不查的话会以为文件变成了一千多字节，把下了一半的清空"""
        resp = connect(self.urlopen, url, dict(self.headers, Range='bytes=0-511'), self.is_cancelled)
        with InterruptibleResponse(resp, self.is_cancelled) as reader:
            return is_page(reader.read(512))

    # ---------------------------------------------------------- 进度
    def _report(self, force=False):
        now = time.monotonic()
        with self._lock:
            self._samples.append((now, self.done))
            while len(self._samples) > 2 and now - self._samples[0][0] > 3.0:
                self._samples.popleft()
            if not force and now - self._last_report < 0.3:
                return
            self._last_report = now
            t0, d0 = self._samples[0]
            speed = (self.done - d0) / (now - t0) if now - t0 > 0.2 else 0
            done, total = self.done, self.total
        if self.on_progress:
            self.on_progress(done, total, int(speed))
        self._save_state()

    def _check_cancel(self):
        if self.is_cancelled():
            raise Cancelled()

    # ---------------------------------------------------------- 续传进度文件
    def _matches(self, segs):
        """进度记的是还没下的洞。只核对洞之间真正写过的区间，不能拿稀疏文件的零来比。"""
        cursor = 0
        with open(self.path, 'rb') as f:
            for start, end in sorted((s.pos(), s.end) for s in segs) + [(self.total, self.total)]:
                if start < cursor:
                    return False
                if start > cursor:
                    length = start - cursor
                    # 电脑端传了资源标识或安装包摘要。没有可靠的共同校验标记时，已写过的全部重读。
                    if self.expected_digest or (self.resource and (not self.bind_part or self.restored)):
                        window = min(self.max_request or 4 * MB, 4 * MB)
                        ranges = ((p, min(window, start - p)) for p in range(cursor, start, window))
                    else:  # 手机同一次运行期间的普通重连仍然只抽样
                        size = length if length <= 384 else 128
                        ranges = [(p, size) for p in sorted({cursor, (cursor + start - size) // 2, start - size})]
                    for offset, size in ranges:
                        if not self._compare(f, offset, size):
                            return False
                cursor = end
        return True

    def _compare(self, f, offset, size):
        end = offset + size
        f.seek(offset)
        while offset < end:
            self._check_cancel()
            h = dict(self.headers, Range=f'bytes={offset}-{end - 1}')
            resp = InterruptibleResponse(connect(self.urlopen, self.urls[0], h, self.is_cancelled), self.is_cancelled)
            try:
                if _status(resp) != 206:
                    if got_page(resp):
                        raise DownloadFailed(PAGE_TEXT)
                    return False
                _check_range(resp, offset, self.total)
                match = _CONTENT_RANGE.search(_header(resp, 'Content-Range'))
                if not match or not offset <= int(match.group(2)) < end:
                    return False
                stop = int(match.group(2)) + 1
                while offset < stop:
                    self._check_cancel()
                    block = resp.read(min(128 * KB, stop - offset))
                    if not block:
                        raise DownloadFailed('核对已下载部分时连接中断')
                    if block != f.read(len(block)):
                        return False
                    offset += len(block)
            finally:
                resp.close()
        return True

    def _load_state(self):
        if not self.state_path or not os.path.isfile(self.path) or os.path.islink(self.path) or os.path.islink(self.state_path):
            return None
        size = os.path.getsize(self.path)
        if not os.path.exists(self.state_path):
            # 单连接留下的前缀没有进度文件，先对过内容才能补齐。
            segs = [_Seg(0, self.total, size)]
            if self.adopt_partial and 0 < size < self.total and self._matches(segs):
                os.truncate(self.path, self.total)
                return segs
            return None
        try:
            with open(self.state_path, encoding='utf-8') as f:
                st = json.load(f)
            if not isinstance(st, dict) or st.get('version', 0) not in (0, 1):
                return None
            if st.get('total') != self.total or size != self.total or not isinstance(st.get('segments'), list):
                return None
            segs = [_Seg(a, b, d) for a, b, d in st['segments']]
            last = 0
            for s in sorted(segs, key=lambda x: x.start):
                if not all(type(i) is int for i in (s.start, s.end, s.done)) or not (last <= s.start <= s.pos() <= s.end <= self.total):
                    return None
                last = s.end
        except (OSError, ValueError, TypeError):
            return None
        if (self.bind_part or self.restored) and (not st.get('file') or st['file'] != part_identity(self.path)
                                                or st.get('resource') != self.resource):
            return None
        if self.bind_part:
            self.part_id = st['file']
        if self.expected_digest and st.get('digest') == self.expected_digest:
            return segs
        if st.get('resource') and self.resource and st['resource'] != self.resource:
            return None
        if st.get('etag') and self.etag and not _same_tag(st['etag'], self.etag):
            return None
        unchanged = not self.bind_part or os.stat(self.path).st_mtime_ns == st.get('mtime_ns')
        if self.bind_part and not unchanged and not self.restored:
            return None
        if unchanged and self.resource and self.resource == st.get('resource') and self.etag and _same_tag(self.etag, st.get('etag')):
            return segs
        if self.restored and self.on_verify:
            self.on_verify()
        return segs if self._matches(segs) else None

    def progress_data(self, total, segments):
        return {'version': 1, 'resource': self.resource, 'etag': self.etag, 'digest': self.expected_digest,
                **({'file': part_identity(self.path), 'mtime_ns': os.stat(self.path).st_mtime_ns} if self.bind_part else {}),
                'total': total, 'segments': segments}

    def _save_state(self, force=False):
        if not self.state_path or not self._segs:
            return
        now = time.monotonic()
        with self._lock:
            if not force and now - self._last_save < 1.0:
                return
            self._last_save = now
            segs = [[s.start, s.end, s.done] for s in self._segs if s.remaining() > 0]
            total = self.total
        try:
            self.check_part()
            fsutil.write_json(self.state_path, self.progress_data(total, segs))
        except OSError:
            pass

    def _drop_state(self):
        if self.state_path:
            for p in (self.state_path, self.state_path + '.tmp'):
                try:
                    os.remove(p)
                except OSError:
                    pass

    # ---------------------------------------------------------- 不支持 Range：单连接
    def _single(self):
        last_err = None
        for url in self.urls:
            self.done = 0
            try:
                resp = InterruptibleResponse(connect(self.urlopen, url, dict(self.headers), self.is_cancelled), self.is_cancelled)
                try:
                    # 服务器给的 Content-Length 才是准数；total_hint 只是估算（如 filesize_approx），
                    # 不能拿来判断下没下完：实际 17 字节、估算 19 时，下完了也会报「下载不完整」
                    length = _header(resp, 'Content-Length')
                    exact = int(length or 0)
                    if _status(resp) == 206:
                        # 顺序下载不再补下一段。即使这段的长度正确，也得覆盖整个文件。
                        span = _CONTENT_RANGE.fullmatch(_header(resp, 'Content-Range').strip())
                        if (not span or span[3] == '*' or int(span[1]) != 0 or int(span[2]) + 1 != int(span[3])
                                or (length and exact != int(span[3]))):
                            raise DownloadFailed('服务器只返回了部分文件，无法顺序下载')
                        exact = int(span[3])
                    if self.expected_size and exact != self.expected_size:
                        raise ChangedStream('返回的文件大小与所选画质不符')
                    if exact:
                        self.total = exact
                    block = resp.read(256 * KB)
                    if is_page(block):
                        raise DownloadFailed(PAGE_TEXT)
                    if self.bind_part and os.path.lexists(self.path):
                        raise ChangedPart()
                    if self.state_path and (os.path.exists(self.state_path) or (os.path.isfile(self.path) and os.path.getsize(self.path))):
                        park_partial(self.path, self.state_path)
                    with open(self.path, 'xb' if self.bind_part else 'wb') as f:
                        self.check_part(f, create=True)
                        while block:
                            self._check_cancel()
                            f.write(block)
                            with self._lock:
                                self.done += len(block)
                                self.fetched += len(block)
                            self._report()
                            block = resp.read(256 * KB)
                finally:
                    resp.close()
                if exact and self.done != exact:
                    raise DownloadFailed(f'下载不完整（{self.done}/{exact}）')
                if not exact:
                    self.total = self.done          # 不知道总大小：下完的就是全部
                return
            except Cancelled:
                raise
            except Exception as e:  # noqa: BLE001
                last_err = e
        raise last_err or DownloadFailed('下载失败')

    # ---------------------------------------------------------- 支持 Range：多连接分段
    def _ranged(self, first_url):
        total = self.total
        segs = self._load_state()
        if segs is None:
            if (self.bind_part or self.restored) and (os.path.lexists(self.path) or os.path.lexists(self.state_path)):
                raise ChangedPart('文件或下载内容发生变化，已保留原来的进度')
            if self.state_path and (os.path.lexists(self.state_path) or
                                    (os.path.lexists(self.path) and (os.path.islink(self.path) or os.path.getsize(self.path)))):
                park_partial(self.path, self.state_path)
            with open(self.path, 'xb' if self.bind_part else 'wb') as f:
                self.check_part(f, create=True)
                sparse = _set_sparse(f)
                f.truncate(total)
            n = max(1, min(self.connections, total // self.min_split or 1))
            part = total // n
            if not sparse and part > FRONT_CHUNK:       # 往后面写之前系统要把中间全填上零：从前往后一小段一小段地下，就不用填
                n, part = total // FRONT_CHUNK, FRONT_CHUNK
            segs = [_Seg(i * part, total if i == n - 1 else (i + 1) * part) for i in range(n)]
        self._segs = segs
        self.done = total - sum(s.remaining() for s in segs)
        self._run_start, self._run_done = time.monotonic(), self.done
        self._fatal = None
        n = min(self.connections, max(1, total // self.min_split))
        self._alive = self._live = n
        self._last_data = self._run_start
        self._idle.clear()
        self._written.clear()
        for i in range(n):
            self._start(i)
        self._watch()
        self._save_state(force=True)
        if self._fatal:
            raise self._fatal
        if any(s.remaining() > 0 for s in self._segs):
            if self.is_cancelled():
                raise Cancelled()
            raise DownloadFailed(f'下载不完整（{self.done}/{total}）')
        self._drop_state()

    def _stopping(self):
        return self._fatal is not None or self.is_cancelled()

    def _start(self, url_i, seg=None):
        threading.Thread(target=self._worker, args=(url_i, seg), daemon=True, name=f'fastdl-{url_i}').start()

    def _watch(self):
        """等所有连接干完活。哪条卡死了就另开一条接着下它剩的；停下时还在等数据的最多再给 1 秒，不等它们超时。"""
        stop_at = 0.0
        while not self._idle.wait(0.2):
            now = time.monotonic()
            stopping = self._stopping()
            if stopping:
                stop_at = stop_at or now + 1.0
            fresh = []
            with self._lock:
                for s in list(self._segs):
                    if stopping:
                        if now >= stop_at and s.busy and s.fetch_start and not s.writing:
                            self._drop(s)
                    elif s.stuck(now) and self._zombies < 3 * self.connections:
                        self._live += 1
                        url_i = s.by.url_i + 1
                        rest = self._drop(s)
                        rest.busy = True
                        if not s.recv:
                            rest.patience = min(2 * s.patience, STALL_MAX)
                        self.stalls += 1
                        fresh.append((url_i, rest))
                quiet = bool(fresh) and now - self._last_data >= STALL
            for url_i, seg in fresh:
                self._start(url_i, seg)
            if quiet and self.on_stall:
                self.on_stall()

    def _drop(self, s):
        """不等这条连接了（调用时拿着锁）：它没下完的部分改成新的一段返回。它哪天醒过来，发现没活干，自己就结束"""
        cur = s.end - s.splittable()
        rest = _Seg(cur, s.end)
        s.end = cur
        s.by.dropped = True
        s.by.file.close()           # 不然文件一直被它占着，下完了改不了名
        self._segs.remove(s)
        self._segs.append(rest)
        self._zombies += 1
        self._gone()
        return rest

    def _gone(self):
        """少了一条干活的连接（调用时拿着锁）"""
        self._live -= 1
        if self._live <= 0:
            self._idle.set()

    def _claim(self):
        """领一段活：① 没人负责的段 ② 把剩余最多的段劈成两半、领后半段 ③ 接管拖后腿的连接剩下的部分
        ④ 都没有：还有段在下载时返回 _WAIT（等一会儿再看），全部下完返回 None"""
        with self._lock:
            busy = False
            for s in self._segs:
                if s.remaining() <= 0:
                    continue
                if not s.busy:
                    s.busy = True
                    return s
                busy = True
            if not busy:
                return None
            best = max((s for s in self._segs if s.busy), key=lambda s: s.splittable(), default=None)
            if best is not None and best.splittable() >= 2 * self.split_min:
                cur = best.end - best.splittable()
                mid = cur + best.splittable() // 2
                mid -= mid % (64 * KB)
                if mid > cur:
                    ns = _Seg(mid, best.end)
                    ns.busy = True
                    best.end = mid          # 原来那条连接下到 mid 就会自己停下
                    self._segs.append(ns)
                    self.steals += 1
                    return ns
            s = self._straggler()
            if s is not None:
                cur = s.end - s.splittable()
                ns = _Seg(cur, s.end)
                ns.busy = True
                s.end = cur                 # 慢连接写完手头这一块就停
                self._segs.append(ns)
                self.steals += 1
                return ns
            return _WAIT

    def _straggler(self):
        now = time.monotonic()
        elapsed = now - self._run_start
        if elapsed <= 0:
            return None
        avg = (self.done - self._run_done) / elapsed / max(1, self._alive)
        worst, worst_speed = None, 0.0
        for s in self._segs:
            if not s.busy or not s.fetch_start or s.splittable() < STEAL_MIN_BYTES:
                continue
            age = now - s.fetch_start
            if age < STEAL_MIN_AGE:
                continue
            speed = s.recv / age
            idle = now - (s.last_recv or s.fetch_start) > STEAL_IDLE
            if (idle or speed < avg / 4) and (worst is None or speed < worst_speed):
                worst, worst_speed = s, speed
        return worst

    def _release(self, seg):
        with self._lock:
            seg.busy = False
            seg.fetch_start = 0.0
            if seg.remaining() <= 0 and seg in self._segs:
                self._segs.remove(seg)

    def _worker(self, n, seg=None):
        """一条连接。seg：接着下卡死的那条剩下的这一段（用第 n 个地址）"""
        if seg is None:                     # 各连接从不同的候选地址开始
            n %= min(self.spread, len(self.urls)) if self.spread else len(self.urls)
        me = _Conn(n)
        try:
            with open(self.path, 'r+b', buffering=0) as me.file:    # 不缓冲：写进去的就在系统里了，保存的进度不会比文件超前
                self.check_part(me.file)
                self._work(me, seg)
        except Exception as e:  # noqa: BLE001 - 文件打不开之类
            with self._lock:
                if not me.dropped:
                    self._fatal = self._fatal or e
        finally:
            with self._lock:
                if me.dropped:
                    self._zombies -= 1
                else:
                    self._gone()

    def _work(self, me, first):
        window = self.slow_window
        failures = no_range = 0
        while not self._stopping():
            seg, first = first or self._claim(), None
            if seg is None:
                return
            if seg is _WAIT:
                self._written.wait(0.25)
                continue
            err = None
            try:
                self._fetch(seg, me, self.urls[me.url_i % len(self.urls)], window)
            except Exception as e:  # noqa: BLE001
                err = e
            progressed = seg.recv >= GOT_SOME           # 放回去之前看：放回去以后别的连接会接着用这一段
            self._release(seg)
            if me.dropped:
                return                          # 卡死过，剩下的已经有别的连接在下了
            if err is None:
                failures = 0
                window = self.slow_window
                continue
            if isinstance(err, Cancelled) or self._stopping():
                return
            if isinstance(err, ChangedStream):
                with self._lock:
                    self._fatal = self._fatal or err
                return
            if isinstance(err, RangeUnsupported):
                # 这个地址不按分段给：换下一个地址；所有地址都这样就停下，交给调用方改用单连接
                no_range += 1
                me.url_i += 1
                if no_range >= len(self.urls):
                    with self._lock:
                        self._fatal = self._fatal or err
                    return
                continue
            if isinstance(err, _Slow):
                me.url_i += 1
                self.switches += 1
                window = min(window * 2, 60.0)      # 换了还慢：放宽判定，避免在慢网下反复重连
                continue
            if progressed:
                failures = 0                    # 断之前下到了东西（有的网络每条连接只让下几 MB）：接着下，不算连续失败
            failures += 1
            me.url_i += 1
            code = _http_code(err)
            with self._lock:
                others = self._alive - 1
                if (code in (403, 429, 503) and failures >= 2) or failures >= 8:
                    if others > 0:          # 服务器不喜欢太多连接：减少连接数，交给其余连接
                        self._alive -= 1
                        return
                    if failures >= (3 if code in (403, 404, 410) else 8):
                        self._fatal = err or DownloadFailed('连接反复中断')
                        return
            # 其他连接可能已经接手这段。全部写完就结束等待，仍由原流程检查缺段和错误。
            self._written.wait(RETRY_STEP * min(failures, 6))

    def _fetch(self, seg, me, url, window):
        """下载这一段剩下的部分，直到这段结束（可能被别的连接劈走了后半段）。收到了多少记在 seg.recv 里。"""
        now = time.monotonic()
        with self._lock:
            start, end = seg.pos(), seg.end
            seg.fetch_start, seg.recv, seg.last_recv, seg.by = now, 0, now, me
        if start >= end:
            return
        if self.max_request:
            end = min(end, start + self.max_request)    # 这次只要一块，下完这块再接着要（还是这条连接）
        try:
            resp = _open_response(self.urlopen, url, dict(self.headers, Range=f'bytes={start}-{end - 1}'))
        except Exception as e:
            if _http_code(e) == 416:
                # 要的位置超出了文件：这个地址现在给的是别的东西（多半是登录网页）。等一会儿重新问，已经下好的先不动
                raise DownloadFailed('服务器上的文件和刚才的不一样') from e
            raise
        try:
            if _status(resp) != 206:
                if got_page(resp):
                    raise DownloadFailed(PAGE_TEXT)     # 下到一半换到了要登录的 Wi-Fi：不是服务器不支持分段，已经下好的不能丢
                raise RangeUnsupported(f'服务器没有按分段返回（HTTP {_status(resp)}）')
            if self.expected_size:
                span = _CONTENT_RANGE.fullmatch(_header(resp, 'Content-Range').strip())
                if not span or int(span[1]) != start or span[3] == '*' or int(span[3]) != self.expected_size:
                    raise ChangedStream('分段与所选画质不符')
            _check_range(resp, start, self.total)
            if self.etag and _strong_tag(resp) and not _same_tag(_strong_tag(resp), self.etag):
                raise DownloadFailed('服务器上的文件和刚才的不一样')
            w_t, w_bytes = time.monotonic(), 0
            bs = 16 * KB                # 一块收完才算收到：从小块开始，网很慢时也看得出来有数据
            while True:
                if self._stopping():
                    if self.is_cancelled():
                        raise Cancelled()
                    return
                seg.want = bs
                t_read = time.monotonic()
                block = resp.read(bs)
                if not block:
                    break
                dt = time.monotonic() - t_read
                # 读取块大小自适应：慢时用小块（能及时发现），快时用大块（省 CPU）。最大 256KB：突然变慢时，一块也不会等太久
                if dt > 0.4:
                    bs = 16 * KB
                elif dt < 0.05 and bs < 256 * KB:
                    bs *= 2
                with self._lock:
                    wpos = seg.pos()
                    n = min(len(block), seg.end - wpos, end - wpos)
                    if n > 0:
                        seg.writing = wpos + n
                if n <= 0:
                    break           # 这段的后半截被别的连接接走了，到头了
                try:
                    me.file.seek(wpos)
                    left = memoryview(block)[:n]
                    while left:
                        written = me.file.write(left)
                        if not written:
                            raise OSError(errno.EIO, '写入磁盘失败')
                        left = left[written:]     # 空间快用光时可能只写了一部分
                except OSError as exc:
                    # 文件操作失败，换下载地址也没用。不能把连接中断的 OSError 一起拦下来。
                    with self._lock:
                        if not me.dropped:
                            self._fatal = self._fatal or exc
                    return
                now = time.monotonic()
                with self._lock:
                    seg.done += n
                    seg.writing = 0
                    seg.recv += n
                    seg.last_recv = self._last_data = now
                    self.done += n
                    self.fetched += n
                    if self.done == self.total:
                        self._written.set()
                w_bytes += n
                self._report()
                if n < len(block) or wpos + n >= end:
                    break
                # 看门狗：这条连接连续 window 秒都低于 slow_bps，而且还有别的线路可换 → 断开换线
                el = now - w_t
                if el >= window:
                    if w_bytes / el < self.slow_bps and len(self.urls) > 1 and seg.remaining() > 0:
                        raise _Slow()
                    w_t, w_bytes = now, 0
        finally:
            resp.close()
        if seg.remaining() > 0 and seg.pos() < end and not self._stopping():
            raise Broken('连接提前断开')


def saved_progress(path, state_path):
    """上次下了一半的文件：(已经下好的字节, 总大小)；没有能接着下的进度返回 (0, 0)"""
    try:
        with open(state_path, encoding='utf-8') as f:
            st = json.load(f)
        total = int(st.get('total') or 0)
        if total <= 0 or os.path.getsize(path) != total:
            return 0, 0
        left = sum(int(b) - int(a) - int(d) for a, b, d in st.get('segments') or [])
        return max(0, total - left), total
    except (OSError, ValueError, TypeError, AttributeError):
        return 0, 0


def download(urls, headers, path, urlopen, **kw):
    return FastDownloader(urls, headers, path, urlopen, **kw).run()
