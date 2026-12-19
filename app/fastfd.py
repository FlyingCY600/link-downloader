"""电脑版：yt-dlp 下载直链格式时用多连接（fastdl）。

yt-dlp 自己的下载器（HttpFD）一个文件只用一条连接，B站 / 抖音 / YouTube 这类直链格式常常跑不满带宽。
这里给 yt-dlp 换一个下载器 FastHttpFD：直链（http/https、不分片、不是直播）的视频 / 音频流交给
fastdl 多连接分段下载（动态拆分、慢连接接管、断点续传，和 AB Download Manager 同一套做法，见 fastdl.py）。
HLS / DASH 分片格式照旧走 yt-dlp（它们本来就是几个片段同时下：设置里的「分片下载线程」）。

只有 params 里有 vd_connections 时才启用（DownloadManager._build_opts 传进来；解析、字幕、安卓都不受影响）：
- vd_connections：每个文件几条连接。1 = 单连接（交给 yt-dlp 自己的下载器，有多连接下了一半的进度时除外）
- vd_should_stop：返回 True 时尽快停下（暂停 / 取消），不用等下一次进度回调
- vd_on_stall：一点数据都没有、正在重新连接时调用（界面上说一声）

续传：多连接下了一半的文件是「xxx.part」（已经是完整大小，中间有空洞）+「xxx.part.vdstate」（还没下完的各段）。
yt-dlp 自己的下载器只看 .part 的大小，会把这种文件当成下完了 —— 所以有 .vdstate 时一定用 FastHttpFD 接着下。
单连接留下的 .part 要先核对内容，确认是同一个资源才接着下。
"""
import logging
import importlib
import inspect
import json
import os
import threading
import time

from . import fastdl

STATE_SUFFIX = '.vdstate'


def state_path(tmpfilename):
    return tmpfilename + STATE_SUFFIX


def candidates(info):
    """下载地址 + 备用地址（B站 的 url_candidates，已经按测速排好序，见 core.pick_fast_urls）"""
    urls = [info.get('vd_verified_url'), info.get('url'), *(info.get('url_candidates') or [])]
    return list(dict.fromkeys(u for u in urls if u))


def eligible(info, params, protocol=None, to_stdout=False):
    """这个格式能不能用多连接下载"""
    if to_stdout or not params or params.get('vd_connections') is None or params.get('test'):
        return False
    if params.get('ratelimit') or params.get('throttledratelimit'):
        return False            # 限速是 yt-dlp 下载器自己做的
    if (protocol or info.get('protocol')) not in ('http', 'https'):
        return False
    if not info.get('format_id'):
        return False            # 字幕、弹幕这些小文件（没有格式编号）
    if info.get('fragments') or info.get('is_live') or info.get('request_data') is not None \
            or info.get('section_start') or info.get('section_end'):
        return False
    return str(info.get('url') or '').startswith(('http://', 'https://'))


def _remove(*paths):
    for p in paths:
        try:
            os.remove(p)
        except OSError:
            pass


# FastHttpFD 用到的 yt-dlp 下载器方法：以后的 yt-dlp（内核更新）万一改了名字，就退回 yt-dlp 自己的下载器
_NEEDED = ('temp_name', 'undo_temp_name', 'sanitize_open', 'report_destination', 'try_rename', '_hook_progress',
           '_get_impersonate_target', 'to_screen', 'report_warning')
_RETRYABLE = (ConnectionError, TimeoutError)

_FD = None


def fd_class():
    """FastHttpFD（第一次用到时再建：要先导入 yt-dlp）"""
    global _FD
    if _FD is not None:
        return _FD
    from yt_dlp.downloader.http import HttpFD
    from yt_dlp.networking import Request
    from yt_dlp.networking.exceptions import HTTPError, TransportError
    from yt_dlp.utils import DownloadCancelled

    class FastHttpFD(HttpFD):
        def _plain(self, filename, info_dict):
            """交给 yt-dlp 自己的单连接。它不看内容：公共 Wi-Fi 的登录网页也当成视频存下来"""
            ok = super().real_download(filename, info_dict)
            try:
                with open(filename, 'rb') as f:
                    page = fastdl.is_page(f.read(512))
            except OSError:
                return ok
            if page:
                _remove(filename)
                raise fastdl.DownloadFailed(fastdl.PAGE_TEXT)
            return ok

        def real_download(self, filename, info_dict):
            conns = max(1, int(self.params.get('vd_connections') or 1))
            tmp = self.temp_name(filename)
            state = state_path(tmp)
            if not self.params.get('continuedl', True):
                _remove(tmp, state, state + '.tmp')
            douyin = info_dict.get('extractor_key') == 'DouyinShare'
            if not douyin and conns <= 1 and not os.path.exists(state) and not os.path.exists(tmp):
                return self._plain(filename, info_dict)
            urls = candidates(info_dict)
            if not urls or not all(hasattr(self, name) for name in _NEEDED):
                if os.path.lexists(state) or os.path.lexists(state + '.tmp'):
                    fastdl.park_partial(tmp, state)  # 保留多连接的旧进度，单连接从头下
                return self._plain(filename, info_dict)

            # 和 yt-dlp 自己的下载器一样：确定临时文件名（非法字符时会被改掉）、先建好文件夹
            os.makedirs(os.path.dirname(os.path.abspath(tmp)) or '.', exist_ok=True)
            stream, tmp = self.sanitize_open(tmp, 'ab')
            stream.close()
            filename = self.undo_temp_name(tmp)
            state = state_path(tmp)
            self.report_destination(filename)

            target = self._get_impersonate_target(info_dict)
            ext = {'impersonate': target} if target is not None else None

            def urlopen(url, headers):
                e = dict(ext or {})
                if attempt == 0 and headers.get('Range') == 'bytes=0-0':
                    e['timeout'] = 10       # 先问文件多大：第一次 10 秒没回应就重来，不等满 20 秒
                return self.ydl.urlopen(Request(url, headers=headers, extensions=e))

            headers = dict(info_dict.get('http_headers') or {})
            chunk = (self.params.get('http_chunk_size')
                     or (info_dict.get('downloader_options') or {}).get('http_chunk_size') or 0)
            should_stop = self.params.get('vd_should_stop') or (lambda: False)
            hook_lock = threading.Lock()
            stopped = []            # 进度回调里抛出的异常（暂停 / 取消就是这样通知下载器的）
            start = time.time()

            def stopping():
                return bool(stopped) or bool(should_stop())

            def on_progress(done, total, speed):
                if stopped:
                    return
                eta = int((total - done) / speed) if speed and total and total > done else None
                with hook_lock:
                    try:
                        self._hook_progress({
                            'status': 'downloading', 'downloaded_bytes': done, 'total_bytes': total or None,
                            'tmpfilename': tmp, 'filename': filename, 'eta': eta, 'speed': speed or None,
                            'elapsed': time.time() - start, 'ctx_id': info_dict.get('ctx_id'),
                        }, info_dict)
                    except Exception as e:  # noqa: BLE001 - 在下载线程里：存起来，回到这里再抛
                        stopped.append(e)

            retries = self.params.get('retries', 10)
            retries = 10 ** 9 if retries == float('inf') else int(retries or 0)
            sleep_fn = (self.params.get('retry_sleep_functions') or {}).get('http')
            attempt = 0
            best = fastdl.saved_progress(tmp, state)[0] if os.path.isfile(state) else 0
            while True:
                dl = fastdl.FastDownloader(
                    urls, headers, tmp, urlopen, on_progress=on_progress, is_cancelled=stopping,
                    connections=conns, total_hint=info_dict.get('filesize') or info_dict.get('filesize_approx') or 0,
                    expected_size=info_dict.get('filesize') if douyin else None,
                    resource=(info_dict.get('extractor_key'), info_dict.get('vd_source_id', info_dict.get('id')),
                              info_dict.get('format_id')),
                    state_path=state, max_request=chunk, adopt_partial=True, spread=1, on_stall=self.params.get('vd_on_stall'))
                try:
                    dl.run()
                    break
                except fastdl.Cancelled:
                    pass
                except fastdl.RangeUnsupported as e:
                    if douyin:
                        raise
                    # 服务器其实不支持分段：删掉多连接的临时文件，交给 yt-dlp 单连接从头下
                    self.report_warning(f'这个地址不支持多连接下载，改用单连接：{e}')
                    _remove(tmp, state, state + '.tmp')
                    return self._plain(filename, info_dict)
                except Exception as e:  # noqa: BLE001
                    if not stopping():
                        if isinstance(e, HTTPError) and e.status < 500 and e.status != 429:
                            raise       # 403 / 404 / 410：地址过期了，交给上面重新解析（进度文件留着，换了地址接着下）
                        if not isinstance(e, (TransportError, fastdl.DownloadFailed, *_RETRYABLE)):
                            raise
                        # 断网、服务器出错：等一会儿再试（和 yt-dlp 自己的下载器一样按 retry_sleep_functions 等），
                        # 只有可续传进度确实增加才重置计数。每次从头收到同一段也会增加 fetched，
                        # 若据此重置，不支持续传或资源反复变化时会一直重试，留下大量临时副本。
                        saved = fastdl.saved_progress(tmp, state)[0] if dl.fetched else 0
                        attempt = 1 if saved > best else attempt + 1
                        best = max(best, saved)
                        if attempt > retries:
                            raise
                        wait = sleep_fn(n=attempt - 1) if sleep_fn else 1
                        self.to_screen(f'[download] Got error: {e}. Retrying ({attempt}/{retries}) in {wait:g}s...')
                        end = time.monotonic() + (wait or 0)
                        while time.monotonic() < end and not stopping():
                            time.sleep(0.2)
                        if not stopping():
                            continue
                if stopped:
                    raise stopped[0]
                raise DownloadCancelled()
            self.to_screen(f'[download] 多连接下载完成：{conns} 条连接，{dl.steals} 次拆分 / 接管，{dl.switches} 次换线，'
                           f'{dl.stalls} 条卡死换掉，用时 {time.time() - start:.1f} 秒')
            size = os.path.getsize(tmp)
            # 改名时文件可能被别的程序占着（杀毒软件）：先记下「全部下完了」，再来一次直接改名，不用从头下
            try:
                with open(state, 'w', encoding='utf-8') as f:
                    json.dump(dl.progress_data(size, []), f)
            except OSError:
                pass                    # 磁盘正好满了之类：视频已经下完了，不能算失败
            self.try_rename(tmp, filename)
            _remove(state)
            self._hook_progress({
                'status': 'finished', 'downloaded_bytes': size, 'total_bytes': size, 'filename': filename,
                'elapsed': time.time() - start, 'ctx_id': info_dict.get('ctx_id'),
            }, info_dict)
            return True

    _FD = FastHttpFD
    return _FD


def can_resume(info, params):
    """检查实际会用的下载器。补丁未启用或直链被改用普通下载器时，不能按文件长度续传。"""
    try:
        select = importlib.import_module('yt_dlp.YoutubeDL').get_suitable_downloader
        if getattr(select, '_vd_patched', False):
            return select(info, params) is fd_class()
    except Exception as exc:
        logging.getLogger(__name__).warning('无法确认多连接续传支持：%s', type(exc).__name__)
    return False


def install():
    """让 YoutubeDL 选下载器时，直链格式换成 FastHttpFD（只换 YoutubeDL 模块里引用的那一个，
    HLS 等下载器内部自己调用的不受影响）。可以重复调用。"""
    mod = importlib.import_module('yt_dlp.YoutubeDL')
    orig = getattr(mod, 'get_suitable_downloader', None)
    if orig is None or getattr(orig, '_vd_patched', False):
        return
    from yt_dlp.downloader.http import HttpFD
    sig = inspect.signature(orig)

    def get_suitable_downloader(*args, **kwargs):
        fd = orig(*args, **kwargs)
        if fd is not HttpFD:
            return fd
        try:        # 按参数名取（以后的 yt-dlp 改了参数也不会出错，最多不用多连接）
            bound = sig.bind(*args, **kwargs)
            bound.apply_defaults()
            a = bound.arguments
            if eligible(a['info_dict'], a.get('params'), a.get('protocol'), a.get('to_stdout')):
                return fd_class()
        except Exception as fallback:  # noqa: BLE001
            logging.getLogger(__name__).info('创建原下载器失败：%s', type(fallback).__name__)
        return fd

    get_suitable_downloader._vd_patched = True
    mod.get_suitable_downloader = get_suitable_downloader
