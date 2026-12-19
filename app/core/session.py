"""创建下载会话，选择连接，处理分片超时。"""
import collections
import io
import logging
import urllib.parse
from .. import fastdl, fragfix, core


def ydl_opener(ydl):
    """给 fastdl 用的 urlopen(url, headers)：走 yt-dlp 的网络层（代理、Cookie 和解析时一致）。"""
    from yt_dlp.networking import Request

    def urlopen(url, headers):
        return ydl.urlopen(Request(url, headers=headers))
    return urlopen


def pick_fast_urls(info, format_ids, ydl, is_cancelled=None):
    """有多个候选地址的格式（目前是 B站）：并行测速，把最快的地址设为下载地址。返回选中的域名列表。"""
    from urllib.parse import urlparse

    fmts = {f.get('format_id'): f for f in info.get('formats') or []}
    chosen, known = [], {}
    for fid in format_ids:
        f = fmts.get(fid)
        cands = (f or {}).get('url_candidates') or []
        if len(cands) < 2:
            continue
        headers = {k: v for k, v in (f.get('http_headers') or info.get('http_headers') or {}).items()
                   if k.lower() != 'cookie'}
        try:
            ranked = fastdl.rank_urls(cands, headers, ydl_opener(ydl), is_cancelled=is_cancelled, known=known)
        except Exception as fallback:  # noqa: BLE001 - 测速失败就用原来的顺序
            logging.getLogger(__package__).info('测速失败，沿用原顺序：%s', type(fallback).__name__)
            continue
        f['url_candidates'] = ranked
        f['url'] = ranked[0]
        chosen.append(urlparse(ranked[0]).hostname)
    return chosen


page_fetch = None       # 用真的浏览器打开网页拿源码的函数（见 extractors.page_fetch），启动时由界面放进来


def new_ydl(opts, cookies=()):
    """cookies：只给这一次用的额外 Cookie（网页嗅探到的资源，带着浏览器里那个页面的 Cookie）。"""
    y = core.yt()
    y.extractors.page_fetch = core.page_fetch
    from_browser = opts.pop(core._BROWSER_KEY, None)
    no_login = opts.pop(core._NO_LOGIN_KEY, ())
    ydl = y.YoutubeDL(opts, auto_init=False)
    stopped = opts.get('vd_reparse_stop')
    if stopped and opts.get('cookiefile'):
        # yt-dlp 关闭时会回写文件。迟到的旧会话不能覆盖暂停后新导入的登录。
        save = ydl.save_cookies

        def save_if_current():
            if not stopped():
                save()
        ydl.save_cookies = save_if_current
    try:
        if hasattr(y.extractors, 'check_patch'):
            y.extractors.check_patch('urlopen')
        _patch_urlopen(ydl)
    except Exception as exc:
        logging.getLogger(__package__).warning('内核补丁 urlopen 未启用：%s', exc)
    y.extractors.register(ydl)
    extra = (core.browser_mode_cookies(*from_browser) if from_browser else []) + core.folder_cookies() + list(cookies)
    if extra:
        jar = ydl.cookiejar
        for c in extra:
            jar.set_cookie(c)
    if no_login:
        for c in core._site_cookies(ydl, no_login):
            ydl.cookiejar.clear(c.domain, c.path, c.name)
    return ydl


_old_tls = set()        # 只会老式加密的服务器（主机名）
_FRAG_TIMEOUTS = (10, 20, 30)


def _read_manifest(req, urlopen, stop, retry):
    """原生 HLS 在分片循环前一次读完整张清单。连接和读正文都可能中断，只重取清单。"""
    from yt_dlp.networking import Response
    from yt_dlp.networking.exceptions import ProxyError, SSLError, TransportError

    def read():
        with urlopen(req.copy()) as response:
            if stop():
                raise fastdl.Cancelled()
            return Response(io.BytesIO(response.read()), response.url, response.headers,
                            response.status, response.reason, response.extensions)

    retries = 2
    for n in range(retries + 1):
        if stop():
            raise fastdl.Cancelled()
        try:
            return fastdl.cancellable(read, stop)
        except (ProxyError, SSLError):
            raise
        except (TransportError, TimeoutError, ConnectionError):
            if n == retries:
                raise
            if stop() or not retry(n + 1, retries):
                raise fastdl.Cancelled() from None


def _patch_urlopen(ydl):
    """1. 有的服务器（斗鱼直播、一些小网站的 CDN）只会老式加密：浏览器连得上，yt-dlp 默认不肯，报「Try using --legacy-server-connect」。
    碰到了就换兼容的方式再连一次，并记住它。只对这一个服务器这样，证书照样检查。
    2. 下载时（有 vd_frag 参数）连接卡死：第一次 10 秒没有数据就重来，同一片再卡住才多等。一律等 20 秒的话，
    分片的视频碰上不稳的网络，进度条窜一节、停 20 秒、再窜一节。"""
    from yt_dlp.networking import Request
    from yt_dlp.networking.exceptions import RequestError
    send = ydl.urlopen
    if not callable(send):
        raise TypeError('urlopen 不可用')
    asked = collections.Counter()
    downloading = ydl.params.get('vd_frag') is not None
    stop = ydl.params.get('vd_cancel')
    manifests = ydl.params.get('vd_manifests')
    stop_http = ydl.params.get('vd_cancel_http')  # 附件等独立会话，连首个请求也能停
    # 过期重解析的等待由调用方打断，旧解析器返回后不能发起后续请求。
    stop_request = ydl.params.get('vd_reparse_stop') or stop_http

    def urlopen(req):
        if stop_request and stop_request():
            raise fastdl.Cancelled()
        req = Request(req) if isinstance(req, str) else req
        if not isinstance(req, Request):
            return send(req)
        if downloading and 'timeout' not in req.extensions:
            key = (req.url, req.headers.get('Range'))
            req.extensions['timeout'] = _FRAG_TIMEOUTS[min(asked[key], len(_FRAG_TIMEOUTS) - 1)]
            asked[key] += 1
        host = urllib.parse.urlsplit(req.url).hostname
        known = host in _old_tls
        if known:
            req.extensions['legacy_ssl'] = True
        try:
            return send(req)
        except RequestError as e:
            if known or 'legacy-server-connect' not in str(e):
                raise
        if stop_request and stop_request():
            raise fastdl.Cancelled()
        _old_tls.add(host)
        ydl.write_debug(f'{host} 只支持老式加密，换兼容的方式连')
        req.extensions['legacy_ssl'] = True
        return send(req)

    def interruptible(req):
        fragment = stop and fragfix.requesting_fragment()
        if manifests and not fragment:
            request = Request(req) if isinstance(req, str) else req
            if (isinstance(request, Request) and request.method == 'GET' and 'Range' not in request.headers
                    and request.url in manifests):
                return _read_manifest(request, urlopen, stop, ydl.params['vd_manifest_retry'])
        if not (fragment or stop_http):
            return urlopen(req)

        def stopped():
            return (stop_http and stop_http()) or (fragment and stop())
        if stopped():
            raise fastdl.Cancelled()
        response = fastdl.cancellable(lambda: urlopen(req), stopped, lambda r: r.close())
        return fastdl.InterruptibleResponse(response, stopped)
    ydl.urlopen = interruptible if stop or stop_http else urlopen
