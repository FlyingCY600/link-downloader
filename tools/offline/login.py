"""登录、嗅探和登录状态。"""
import contextlib
import http.cookiejar
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
from testkit import PROGRAMS, needs, needs_program, BRIDGE, ROOT
from app import core, page_sniff
from .support import _Server, _cookie
from . import _TMP


class SniffCookieTest(unittest.TestCase):
    def test_same_site_handles_two_part_suffix(self):
        self.assertFalse(page_sniff._same_site('https://a.sina.com.cn/x', 'https://evil.com.cn/y'))
        self.assertTrue(page_sniff._same_site('https://www.weibo.com/x', 'https://video.weibo.com/y'))
        self.assertFalse(page_sniff._same_site('https://www.weibo.com/x', 'https://evilweibo.com/y'))

    def test_cookies_matched_per_url(self):
        jar = [_cookie('SID', 'google', '.google.com'), _cookie('YSC', 'yt', '.youtube.com'),
               _cookie('sec', 's', '.youtube.com', secure=True), _cookie('p', 'root', '.youtube.com'),
               _cookie('p', 'deep', '.youtube.com', path='/watch'), _cookie('host', 'h', 'm.youtube.com')]
        self.assertEqual(page_sniff._cookies_for('https://www.youtube.com/watch?v=1', jar),
                         {'YSC': 'yt', 'sec': 's', 'p': 'deep'})
        self.assertEqual(page_sniff._cookies_for('http://www.youtube.com/', jar), {'YSC': 'yt', 'p': 'root'})
        self.assertEqual(page_sniff._cookies_for('https://m.youtube.com/watchlater', jar),
                         {'YSC': 'yt', 'sec': 's', 'p': 'root', 'host': 'h'})
        self.assertIsNone(page_sniff._cookies_for('https://evil.com/', jar))

    def test_redirect_to_other_host_drops_cookies(self):
        def handle(h, n):
            if h.path == '/start':
                h.send_response(302)
                h.send_header('Location', f'http://localhost:{srv.port}/landed')
                h.end_headers()
            else:
                h.send_response(200)
                h.send_header('Content-Type', 'text/html')
                h.end_headers()
                h.wfile.write(b'<html></html>')
        srv = _Server(handle)
        try:
            import requests
            r = page_sniff._fetch(requests.Session(), f'http://127.0.0.1:{srv.port}/start',
                                  cookies=[_cookie('SESSDATA', 'secret', '127.0.0.1')])
            self.assertEqual(r.status_code, 200)
            self.assertEqual(srv.seen[0][2], 'SESSDATA=secret')     # 本站请求带着
            self.assertTrue(srv.seen[1][0].startswith('localhost'))
            self.assertIsNone(srv.seen[1][2])                       # 跳到别的主机就不带
        finally:
            srv.close()


class PageWatchTest(unittest.TestCase):
    """手机版「从网页里找视频」的第二步：网页组件在后台打开网页，把看到的交给 page_sniff.from_browser"""
    M3U8 = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=1280x720\nv720.m3u8\n'

    def setUp(self):
        self.asked = []

        def handle(h, n):
            self.asked.append((h.path, h.headers.get('Referer'), h.headers.get('User-Agent')))
            body = {'/m/a.m3u8?t=1': self.M3U8, '/m/v720.m3u8': '#EXTM3U\n#EXTINF:8.0,\na.ts\n#EXT-X-ENDLIST'}.get(h.path, '').encode()
            size = 9_000_000 if '/stream/' in h.path else 50_000 if '/ad' in h.path else len(body)
            h.send_response(200)
            h.send_header('Content-Type', 'video/mp4' if size != len(body) else 'application/vnd.apple.mpegurl')
            h.send_header('Content-Length', str(size))
            h.end_headers()
            if h.command == 'GET':
                h.wfile.write(body)
        self.srv = _Server(handle)
        self.addCleanup(self.srv.close)
        self.b = f'http://127.0.0.1:{self.srv.port}'

    def look(self, hits=(), html='', drm=False):
        return page_sniff.from_browser({'title': ' 第 1\n集 ', 'url': 'https://site.com/v/1', 'html': html, 'ua': 'UA-PHONE', 'drm': drm,
                                        'hits': [{'url': self.b + u, 'referer': r} for u, r in hits]}, 'https://site.com/short')

    def test_shared_probe_deadline(self):
        found = [(f'https://example.invalid/{i}.m3u8', 'hls', '', '') for i in range(8)]
        for cancel in (False, True):
            clock, waits, responses = [100.0], [], []
            def get(url, **kwargs):
                waits.append(kwargs['timeout'])
                clock[0] += min(6, waits[-1])
                r = mock.Mock(status_code=200, url=url, headers={})
                r.iter_content.return_value = [b'#EXTM3U\n#EXTINF:2,\na.ts\n#EXT-X-ENDLIST\n']
                responses.append(r)
                return r
            with mock.patch.object(page_sniff, 'time', types.SimpleNamespace(monotonic=lambda: clock[0])):
                found_items = page_sniff._resources(types.SimpleNamespace(get=get), found, self.b, '',
                                                    stopped=lambda: cancel and len(waits) == 1)
                self.assertEqual(len(found_items), 1 if cancel else 3)
            self.assertEqual(waits, [12] if cancel else [12, 9, 3])
            self.assertLessEqual(clock[0], 115)
            for r in responses:
                r.close.assert_called_once()

    def test_probe_fallback_uses_remaining_budget(self):
        for cancel in (False, True):
            clock = [0]
            denied = mock.Mock(status_code=403, headers={})
            res = mock.Mock(status_code=206, headers={})
            def head(*args, **kwargs):
                clock[0] += 10
                return denied
            session = types.SimpleNamespace(head=head, get=mock.Mock(return_value=res))
            with mock.patch.object(page_sniff, 'time', types.SimpleNamespace(monotonic=lambda: clock[0])):
                page_sniff._resources(session, [(self.b + '/a.mp4', 'file', '', '')], self.b, '',
                                      stopped=lambda: cancel and clock[0] > 0)
            if cancel:
                session.get.assert_not_called()
            else:
                self.assertLessEqual(session.get.call_args.kwargs['timeout'], 5)
                res.close.assert_called_once()
            denied.close.assert_called_once()

    def test_probe_nested_deadline(self):
        for body in (b'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=50000\na.m3u8\n',
                     b'#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n#EXTINF:2,\na.m4s\n'):
            clock, waits = [0], []
            def get(url, **kwargs):
                waits.append(kwargs['timeout'])
                clock[0] += 11
                r = mock.Mock(status_code=200, url=url, headers={})
                r.iter_content.return_value = [body]
                return r
            with mock.patch.object(page_sniff, 'time', types.SimpleNamespace(monotonic=lambda: clock[0])):
                page_sniff._resources(types.SimpleNamespace(get=get), [(self.b + '/a.m3u8', 'hls', '', '')], self.b, '')
            self.assertEqual(waits, [12, 4])

    def test_regular_pages(self):
        pages = {'/frame': '<audio src="/voice.m4a"></audio><iframe src="/video"></iframe>',
                 '/video': '<video src="/direct.mp4"></video>', '/voice': '<audio src="/voice.m4a"></audio>',
                 '/none': '<title>无媒体</title>', '/preview': '<video src="/preview.mp4"></video>'}

        def serve(h, n):
            body = pages.get(h.path, '').encode()
            h.send_response(200)
            h.send_header('Content-Type', 'text/html; charset=utf-8' if body else
                          'audio/mp4' if h.path.endswith('.m4a') else 'video/mp4')
            h.send_header('Content-Length', str(len(body) or 3000000))
            h.end_headers()
            h.wfile.write(body)
        server = _Server(serve)
        self.addCleanup(server.close)

        def load(path):
            return page_sniff.sniff_static(f'http://127.0.0.1:{server.port}' + path)[1]

        self.assertTrue(page_sniff.has_main(load('/video')))
        self.assertTrue(page_sniff.has_main(load('/frame')))
        self.assertFalse(page_sniff.has_main(load('/preview')))
        self.assertTrue(page_sniff.audio_only(load('/voice')))
        self.assertEqual(load('/none'), [])

    def test_quality_signatures_and_preview(self):
        hits = [('/stream/preview.mp4', ''), ('/ads/promo.mp4', '')]
        hits += [(f'/stream/main.mp4?quality={n}&t={i}', '') for i, n in enumerate((360, 720, 720, 1080))]
        html = ''.join(f'<video src="{self.b}{p}"></video>' for p, _ in hits)
        static = page_sniff.find_in_html(html, self.b)
        self.assertEqual(len([p for p, *_ in static if '/main.' in p]), 3)
        _, found, _ = self.look(hits, html)
        main = [r for r in page_sniff.ordered(found) if not r.small]
        self.assertEqual([r.heights for r in main], [[1080], [720], [360]])
        self.assertEqual(len(set(r.stable_id() for r in main)), 3)
        self.assertEqual(len(self.asked), 4)  # 去重后才请求，广告不请求，预览仅在小文件里
        self.assertFalse(page_sniff.has_main([next(r for r in found if 'preview' in r.url)]))

    def test_main_after_previews(self):
        hits = [(f'/stream/preview-{n}.mp4', '') for n in range(22)]
        _, found, _ = self.look(hits + [('/stream/main.mp4', '')])
        self.assertTrue(page_sniff.has_main(found))
        self.assertLessEqual(len(self.asked), 20)

    def test_phone_retains_same_video_qualities(self):
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        hits = [(f'/stream/main.mp4?quality={n}&t={i}', '') for i, n in enumerate((360, 720, 720, 1080))]
        _, found, _ = self.look(hits)
        ydl = mock.MagicMock()
        ydl.extract_info.side_effect = lambda url, **kw: {'formats': [dict(url=url, format_id='http', ext='mp4')]}
        ydl.sanitize_info.side_effect = lambda x: x
        with mock.patch.object(b, '_core', core), mock.patch.object(core, 'new_ydl', lambda o: contextlib.nullcontext(ydl)), \
                mock.patch.object(core, 'name_hls_audio', lambda y, x: x), mock.patch.object(core, 'tidy_live', lambda x, y: x):
            info = b._first_video(found, '样本', {})
            _, mixed, _ = self.look([('/stream/main.mp4?id=a&quality=1080', ''),
                                     ('/stream/main.mp4?id=b&quality=720', '')])
            separate = b._first_video(mixed, '样本', {})
            self.assertEqual(len(separate['formats']), 1)
            _, equal, _ = self.look([('/stream/main.mp4?id=a&quality=720', ''),
                                     ('/stream/main.mp4?id=b&quality=720', '')])
            self.assertEqual(len({r.stable_id() for r in equal}), 2)
        self.assertEqual([o.res for o in core.build_options(info) if o.kind == 'video'], [1080, 720, 360])
        self.assertEqual(len({f['format_id'] for f in info['formats']}), 3)

    def test_dynamic_desktop(self):
        from app import sniffer
        sn = sniffer.Sniffer(self.b)
        for p in ['ad.mp4', 'preview.mp4', 'play.mp4?quality=720&t=1', 'play.mp4?quality=720&t=2',
                  'play.mp4?quality=1080', 'track-360p.mp4', 'track-480p.mp4', 'track-720p.mp4', 'track-1080p.mp4']:
            sn._on_response({'response': {'url': self.b + '/' + p, 'status': 200, 'mimeType': 'video/mp4'}}, 'page')
        self.assertEqual(len([r for r in sn.resources if not r.small]), 6)
        self.assertFalse(any('/ad.' in r.url for r in sn.resources))

    def test_audio_only_and_no_media(self):
        from app import sniffer
        _, found, _ = self.look(html='<audio src="' + self.b + '/stream/song.m4a"></audio>')
        self.assertEqual(len(found), 1)
        self.assertFalse(page_sniff.ordered(found))
        self.assertFalse(page_sniff.has_main(found))
        self.assertTrue(page_sniff.audio_only(found))
        self.assertFalse(page_sniff.audio_only([]))
        for kind in ('hls', 'dash'):
            res = sniffer.Resource('test', kind, self.b, kind, mime='audio/unknown')
            self.assertTrue(page_sniff.audio_only([res]))
        sn = sniffer.Sniffer(self.b)
        sn._on_response({'response': {'url': self.b + '/stream', 'status': 200, 'mimeType': 'audio/mpeg'}}, 'page')
        self.assertTrue(page_sniff.audio_only(sn.resources))
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        with mock.patch.object(page_sniff, 'sniff_static', return_value=('样本', found)), mock.patch.object(b, '_page_watch', None):
            with self.assertRaises(page_sniff.AudioOnly):
                b._sniff_page(self.b, {})

    def test_stopped_before_open(self):
        from app import sniffer
        with mock.patch.object(sniffer.Sniffer, 'start') as start:
            sn, cookies = page_sniff.sniff_dynamic(self.b, stopped=lambda: True)
        start.assert_not_called()
        self.assertFalse(sn.resources or cookies)

    def test_player_requests(self):
        title, found, drm = self.look([('/ads/1.mp4', ''), ('/m/a.m3u8?t=1', 'https://player.com/x?k=1'), ('/stream/123?sign=1', '')])
        self.assertEqual((title, drm), ('第 1 集', False))
        self.assertEqual([(r.kind, r.label, r.heights, r.small) for r in found], [('hls', 'HLS', [720], False), ('file', '视频', [], False)])      # 广告不要
        # 带着播放器那一页的来源去要（很多网站有防盗链）；没有的话用这个网页的
        self.assertEqual(found[0].headers, {'Referer': 'https://player.com/x?k=1', 'Origin': 'https://player.com', 'User-Agent': 'UA-PHONE'})
        self.assertEqual(found[1].headers['Referer'], 'https://site.com/v/1')
        self.assertIn(('/m/a.m3u8?t=1', 'https://player.com/x?k=1', 'UA-PHONE'), self.asked)
        self.assertEqual(found[0].page_url, 'https://site.com/v/1')

    def test_address_in_the_finished_page(self):
        """播放器没去请求，但是地址写在网页最后的样子里；请求过的不重复列"""
        _t, found, _d = self.look([('/stream/9.mp4', '')], f'<video src="{self.b}/stream/9.mp4?x=2"></video><source src="{self.b}/stream/8.mp4">')
        self.assertEqual([r.url for r in found], [f'{self.b}/stream/9.mp4', f'{self.b}/stream/8.mp4'])

    def test_encrypted(self):
        _t, found, drm = self.look([('/m/a.m3u8?t=1', '')], drm=True)
        self.assertTrue(drm and found[0].protected)
        self.assertEqual(self.look(drm=True)[1:], ([], True))

    def test_bridge_falls_back_to_the_page(self):
        """android_bridge._sniff_page：网页源码里没有，或者不让读，就打开网页看；都没有时说得出网页的标题、是不是加了密"""
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        ok = lambda found, title, opts: {'title': title, 'n': len(found)} if found else None
        for static in (mock.Mock(side_effect=page_sniff.SniffError('网页打不开（HTTP 403）')), mock.Mock(return_value=('源码标题', []))):
            # 说明是打印到手机日志里的；GitHub 上的 Windows 命令行印不出中文，会报错
            with mock.patch.object(page_sniff, 'sniff_static', static), mock.patch.object(b, '_first_video', ok), \
                    mock.patch.object(page_sniff, 'from_browser', lambda data, url, log: data), contextlib.redirect_stdout(io.StringIO()):
                with mock.patch.object(b, '_page_watch', lambda url: ('网页标题', ['r'], False)):
                    self.assertEqual(b._sniff_page('https://a.com/1', {}), ({'title': '网页标题', 'n': 1}, False, '网页标题'))
                with mock.patch.object(b, '_page_watch', lambda url: ('Just a moment...', [], False)):
                    self.assertEqual(b._sniff_page('https://a.com/1', {}), (None, False, 'Just a moment...'))
                with mock.patch.object(b, '_page_watch', lambda url: ('', [], True)):
                    self.assertEqual(b._sniff_page('https://a.com/1', {})[:2], (None, True))
                with mock.patch.object(b, '_page_watch', None):             # 系统没有网页组件
                    self.assertEqual(b._sniff_page('https://a.com/1', {})[:2], (None, False))


class SniffPageAddressTest(unittest.TestCase):
    """群友反馈（2.9.2）：ewt360 这样的单页应用，网址靠 # 后面那截区分是哪个视频"""
    URL = 'https://site.com/study/#/play?id=1&part=2'

    def test_keeps_the_part_after_hash(self):
        """浏览器报的网页地址不带 # 后面那截：记下来的要是原来完整的，回到网页重新找才不会落到首页"""
        from app import sniffer
        sn = sniffer.Sniffer(self.URL)
        sn._on_request({'requestId': '1', 'documentURL': 'https://site.com/study/',
                        'request': {'url': 'https://cdn.site.com/a.m3u8', 'method': 'GET', 'headers': {}}}, 'page')
        sn._on_response({'requestId': '1', 'response': {'url': 'https://cdn.site.com/a.m3u8', 'status': 200,
                                                         'mimeType': 'application/vnd.apple.mpegurl'}}, 'page')
        sn._on_request({'requestId': '2', 'documentURL': 'https://player.com/embed/9',
                        'request': {'url': 'https://cdn.site.com/b.m3u8', 'method': 'GET', 'headers': {}}}, 'frame')
        sn._on_response({'requestId': '2', 'response': {'url': 'https://cdn.site.com/b.m3u8', 'status': 200,
                                                         'mimeType': 'application/vnd.apple.mpegurl'}}, 'frame')
        self.assertEqual([r.page_url for r in sn.resources], [self.URL, 'https://player.com/embed/9'])
        self.assertEqual(sniffer.whole_page('https://site.com/other/', self.URL), 'https://site.com/other/')    # 跳到别的页面了
        self.assertEqual(sniffer.whole_page('https://site.com/study/#/home', self.URL), 'https://site.com/study/#/home')
        self.assertEqual(sniffer.whole_page('', self.URL), '')

    def test_static_page(self):
        with mock.patch.object(page_sniff, '_probe', return_value=True):
            found = page_sniff._resources(None, [('https://cdn.site.com/a.mp4', 'file', '视频', '')], 'https://site.com/study/', '标题',
                                          opened=self.URL)
        self.assertEqual((found[0].page_url, found[0].headers['Referer']), (self.URL, 'https://site.com/study/'))

    def test_private_key_line(self):
        """密钥行不是标准写法（没有 METHOD=）：网站自己的加密。找到时就标成下不了，下载时说清楚，不是一句「失败：'METHOD'」"""
        from app import fragfix, sniffer
        head = '#EXTM3U\n#EXT-X-TARGETDURATION:10\n'
        tail = '\n#EXTINF:10,\n1.ts\n#EXT-X-ENDLIST\n'
        for key, private in (('#EXT-X-KEY:METHOD=AES-128,URI="k.key",IV=0x01', False), ('#EXT-X-KEY:METHOD=NONE', False), ('', False),
                             ('#EXT-X-KEY:URI="k.key",KEYFORMAT="site"', True), ('#EXT-X-KEY:MEATHOD=AES-128,URI="k.key"', True),
                             ('#EXT-X-KEY:method=AES-128,URI="k.key"', True)):
            self.assertEqual(sniffer.parse_m3u8(head + key + tail, 'https://a.com/')['protected'], private, key)
            self.assertEqual(fragfix.private_key(head + key + tail), private, key)
        from yt_dlp.downloader.hls import HlsFD
        from yt_dlp.utils import DownloadError
        with core.new_ydl({'quiet': True}):
            pass
        with self.assertRaises(DownloadError) as e:
            HlsFD.can_download(head + '#EXT-X-KEY:URI="k.key"' + tail, {'url': 'https://a.com/a.m3u8'})
        hint, _raw = core.friendly_error(e.exception, 'https://a.com/v/1')
        self.assertIn('加了密', hint)
        self.assertTrue(HlsFD.can_download(head + '#EXT-X-KEY:METHOD=NONE' + tail, {'url': 'https://a.com/a.m3u8'}))


class SniffReadLimitTest(unittest.TestCase):
    """网页嗅探读内容有上限：服务器不理 Range、一直发几十 MB 时，读到上限就断开，不整个读进内存"""

    def _serve(self, ctype, total):
        sent = [0]

        def handle(h, n):
            h.send_response(200)
            h.send_header('Content-Type', ctype)
            h.send_header('Content-Length', str(total))
            h.end_headers()
            block = b'<p>' + b'x' * 65530 + b'\n'
            try:
                while sent[0] < total:
                    h.wfile.write(block)
                    sent[0] += len(block)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
        return _Server(handle), sent

    def test_huge_page_is_cut_at_limit(self):
        srv, sent = self._serve('text/html', 40 << 20)
        try:
            import requests
            r = page_sniff._fetch(requests.Session(), f'http://127.0.0.1:{srv.port}/big')
            text = page_sniff._text(r, 1 << 20)
            self.assertEqual(len(text.encode()), 1 << 20)
            threading.Event().wait(0.5)
            self.assertLess(sent[0], 20 << 20)           # 远没发完 40 MB 就被断开了
        finally:
            srv.close()

    def test_video_url_is_not_read_at_all(self):
        srv, sent = self._serve('video/mp4', 40 << 20)
        orig = page_sniff._session
        try:
            page_sniff._session = lambda: (__import__('requests').Session(), False)
            with self.assertRaises(page_sniff.SniffError):
                page_sniff.sniff_static(f'http://127.0.0.1:{srv.port}/v.mp4')
            threading.Event().wait(0.5)
            self.assertLess(sent[0], 20 << 20)
        finally:
            page_sniff._session = orig
            srv.close()

    def test_charset_from_meta(self):
        def handle(h, n):
            h.send_response(200)
            h.send_header('Content-Type', 'text/html')
            h.end_headers()
            h.wfile.write('<meta charset="gbk"><title>中文标题</title>'.encode('gbk'))
        srv = _Server(handle)
        try:
            import requests
            r = page_sniff._fetch(requests.Session(), f'http://127.0.0.1:{srv.port}/')
            self.assertIn('中文标题', page_sniff._text(r, 1 << 20))
        finally:
            srv.close()


class LoginCheckTest(unittest.TestCase):
    """登录还有没有效：带着登录信息去问网站。没连上、说不准的不能说成「失效」"""

    class Net:
        def __init__(self, answers, cookies):
            self.answers, self.asked = answers, []
            self.jar = http.cookiejar.CookieJar()
            for domain, name in cookies:
                self.jar.set_cookie(http.cookiejar.Cookie(0, name, 'v', None, False, domain, True, True, '/', True, True, int(time.time()) + 9999, False, None, None, {}))

        def get(self, url, headers=None, data=None, size=0):
            self.asked.append((url, headers or {}))
            got = self.answers(url) if callable(self.answers) else self.answers
            if isinstance(got, Exception):
                raise got
            return (*got, url)[:3]

        def cookie(self, key, name):
            return 'v'

    def setUp(self):
        from app import login_check
        self.lc = login_check
        login_check.forget()
        self.addCleanup(login_check.forget)

    def ask(self, key, answers, cookies=None, **k):
        net = self.Net(answers, cookies if cookies is not None else [('.' + key, self.lc.SITES[key][2][0])])
        r = self.lc.check(key, None, net=net, **k)
        return r.state, r.who, r.offline

    def test_answers(self):
        for key, answer, want in (
                ('youtube.com', (200, '{"LOGGED_IN":true}'), ('ok', '')), ('youtube.com', (200, '{"LOGGED_IN": false}'), ('bad', '')), ('youtube.com', (200, '请同意条款'), ('saved', '')),
                ('x.com', (200, '{"users":[{"screen_name":"abc"}]}'), ('ok', '@abc')), ('x.com', (401, '{"errors":[{"code":32}]}'), ('bad', '')), ('x.com', (404, ''), ('saved', '')),
                ('tiktok.com', (200, '{"data":{"user_id_str":"1","username":"abc"},"message":"success"}'), ('ok', '@abc')),
                ('tiktok.com', (200, '{"data":{"name":"session_expired","error_code":13},"message":"error"}'), ('bad', '')), ('tiktok.com', (200, '<html>'), ('saved', '')),
                ('instagram.com', (200, '{"username":"a.b_c"}'), ('ok', '@a.b_c')), ('instagram.com', (200, '', 'https://www.instagram.com/'), ('bad', '')),
                ('instagram.com', (200, '', 'https://www.instagram.com/accounts/login/?next=x'), ('bad', '')), ('instagram.com', (200, '', 'https://www.instagram.com/challenge/'), ('saved', '')),
                ('vimeo.com', (200, '{"user":null,"jwt":"x"}'), ('bad', '')), ('vimeo.com', (200, '{"user":{"display_name":"小明"}}'), ('ok', '小明')), ('vimeo.com', (200, '{}'), ('saved', '')),
                ('facebook.com', (200, '"USER_ID":"0"'), ('bad', '')), ('facebook.com', (200, '"USER_ID":"123"'), ('ok', '')),
                ('twitch.tv', (200, '{"login":"abc"}'), ('ok', 'abc')), ('twitch.tv', (401, '{}'), ('bad', '')),
                ('weibo.com', (200, '{"data":{"login":false}}'), ('saved', '')), ('weibo.com', (200, '{"data":{"login":true}}'), ('ok', '')),
                ('xiaohongshu.com', (200, '"loggedIn":true'), ('ok', '')), ('xiaohongshu.com', (200, '', 'https://www.xiaohongshu.com/login?r=1'), ('bad', '')),
                ('tencent.com', (401, '{"error":{"code":"20000"}}'), ('bad', '')), ('tencent.com', (200, '{"code":0,"data":{}}'), ('ok', '')), ('tencent.com', (500, ''), ('saved', '')),
                ('reddit.com', (200, ''), ('saved', ''))):
            with self.subTest(key=key, answer=answer):
                self.lc.forget()
                self.assertEqual(self.ask(key, answer), (*want, False))

    def test_x_unconfirmed_is_not_a_verdict(self):
        logs = []
        key = 'x.com'
        good = (200, '{"users":[{"screen_name":"example"}]}')
        self.assertEqual(self.ask(key, good)[0], 'ok')
        for response in ((200, '{"users":[{}]}'), (200, '{"users":42}'),
                         (200, '<html>home</html>'), (401, '<html>login</html>'),
                         (403, ''), (429, ''), (503, ''), ValueError('fake-account?private=secret')):
            with self.subTest(kind=type(response).__name__):
                result = self.lc.check(key, None, force=True, net=self.Net(response, [('.x.com', 'auth_token')]),
                                       log=lambda *v: logs.append(str(v)))
                self.assertEqual((result.state, result.offline), ('saved', False))
                self.assertIn('未确认', result.text)
                self.assertEqual(self.ask(key, good)[0], 'ok')
        self.assertNotIn('secret', str(logs))
        self.assertNotIn('fake-account', str(logs))
        self.assertEqual(self.ask(key, TimeoutError(), force=True), ('saved', '', True))
        self.assertEqual(self.ask(key, (401, '{"errors":[{"code":32}]}'))[0], 'bad')
        self.assertEqual(self.ask(key, good, [])[0], 'none')

    def test_x_phone_save_and_check_again(self):
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        import bridge_login as login
        net = self.Net(RuntimeError('private-example'), [('.x.com', 'auth_token'), ('.youtube.com', 'LOGIN_INFO')])
        with mock.patch.object(self.lc, '_Net', return_value=net), mock.patch.object(b, '_settings', return_value=None), \
                mock.patch.object(login, '_cookie_files', return_value=['x.com', 'youtube.com']), \
                mock.patch.object(login, '_login_saved', return_value=True), mock.patch.object(b, '_print') as log:
            first = json.loads(login.login_test('x.com'))
            self.assertFalse(first['offline'])
            self.assertIn('未确认', first['text'])
            net.answers = lambda url: (200, '{"users":[{"screen_name":"fake"}]}') if 'x.com' in url else (200, '{"LOGGED_IN":true}')
            for force in (True, False):
                states = json.loads(login.logins_check(force))
                self.assertEqual([s['state'] for s in states.values()], ['ok', 'ok'])
            self.assertEqual(len(list(net.jar)), 2)
            self.assertNotIn('private-example', str(log.call_args_list))
            self.assertNotIn('@fake', str(log.call_args_list))

    def test_offline_is_not_expired(self):
        self.assertEqual(self.ask('x.com', OSError('timed out')), ('saved', '', True))
        self.assertEqual(self.ask('x.com', (200, '{"users":[{"screen_name":"abc"}]}')), ('ok', '@abc', False))       # 没连上的结果不留着

    def test_without_login_cookie(self):
        """有这个网站的 Cookie、可是没有登录的那一条：不用问网站。保存过登录信息的算失效（以前照样写「已登录」）"""
        boom = AssertionError('不该去问')
        self.assertEqual(self.ask('vimeo.com', boom, []), ('none', '', False))
        self.assertEqual(self.ask('vimeo.com', boom, [('.vimeo.com', 'vuid')]), ('none', '', False))
        self.assertEqual(self.ask('vimeo.com', boom, [('.vimeo.com', 'vuid')], saved=True), ('bad', '', False))
        self.assertEqual(self.ask('abc.com', boom, [('.abc.com', 'sid')]), ('saved', '', False))               # 不认得的网站：有 Cookie，说不准
        self.assertEqual(self.ask('abc.com', boom, []), ('none', '', False))

    def test_asked_once(self):
        """一批链接一起失败时只问一次；换了登录、点「重新检查」才再问"""
        asked = []

        def answer(url):
            asked.append(url)
            return 200, '{"users":[{"screen_name":"abc"}]}'
        for _ in range(3):
            self.ask('x.com', answer)
        self.assertEqual(len(asked), 1)
        self.ask('x.com', answer, force=True)
        self.ask('x.com', answer, [('.x.com', 'auth_token'), ('.twitter.com', 'auth_token')])
        self.assertEqual(len(asked), 2)
        net = self.Net(answer, [('.x.com', 'auth_token')])
        next(iter(net.jar)).value = '换了一个账号'
        self.lc.check('x.com', None, net=net)
        self.assertEqual(len(asked), 3)

    def test_dead_login_does_not_block_public_posts(self):
        """X 收到失效的登录，连公开的推文也不给看（Could not authenticate you）：不带登录再试一次；
        登录还有效、没登录过、没连上网的不多试。网站自己在回应里把登录那条 Cookie 删了，也算失效"""
        cookie = lambda name, domain: http.cookiejar.Cookie(0, name, 'v', None, False, domain, True, True, '/', True, True, int(time.time()) + 9999, False, None, None, {})

        def go(url, error, state, login=True, dropped=False, second=None):
            calls, asked = [], []

            class Ydl:
                urlopen, params = None, {}

                def __init__(self, opts):
                    self.cookiejar = http.cookiejar.CookieJar()
                    for d, n in (('.x.com', 'auth_token'), ('.twitter.com', 'auth_token'), ('.x.com', 'guest_id'), ('.twitch.tv', 'auth-token'), ('.bilibili.com', 'buvid3')):
                        if login or n in ('guest_id', 'buvid3'):
                            self.cookiejar.set_cookie(cookie(n, d))

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    pass

                def sanitize_info(self, info):
                    return info

                def extract_info(self, u, download):
                    have = sorted(f'{c.domain} {c.name}' for c in self.cookiejar)
                    calls.append(have)
                    if len(calls) > 1 and not second:
                        return {'id': 'ok'}
                    if dropped:
                        self.cookiejar.clear()
                    raise RuntimeError(second if len(calls) > 1 else error)

            def ask(net):
                asked.append(1)
                return state
            fake = type('M', (), {'YoutubeDL': staticmethod(lambda o, auto_init=False: Ydl(o)), 'extractors': type('E', (), {'register': staticmethod(lambda y: None)})})
            self.lc.forget()
            with mock.patch.object(core, 'yt', lambda: fake), mock.patch.object(core, 'folder_cookies', lambda: []), \
                    mock.patch.dict(self.lc._ASK, {'x.com': ask, 'twitch.tv': ask}):
                try:
                    r = core.extract({}, url, log=lambda *a: None)
                except RuntimeError as e:
                    r = str(e)
            return r, calls, len(asked)

        x, denied = 'https://x.com/a/status/1', '[twitter] 1: Error(s) while querying API: Could not authenticate you; please report this issue on'
        r, calls, asked = go(x, denied, 'saved')
        self.assertEqual((r, asked), ({'id': 'ok'}, 0))                                              # X 已经明说了：不用再问
        self.assertEqual(calls[1], ['.bilibili.com buvid3', '.twitch.tv auth-token'])                # 只去掉 X 的，别的网站照旧
        self.assertEqual(go('https://www.twitch.tv/videos/1', 'HTTP Error 401: Unauthorized', 'bad')[::2], ({'id': 'ok'}, 1))
        self.assertEqual(go(x, 'Something odd', 'ok')[0], 'Something odd')                           # 登录还有效：就是别的原因
        self.assertEqual(go(x, 'Something odd', 'saved')[0], 'Something odd')                        # 说不准
        self.assertEqual(go(x, 'Something odd', 'saved', dropped=True)[0], {'id': 'ok'})             # 网站自己删掉了登录
        r, calls, asked = go(x, 'Something odd', 'bad', login=False)
        self.assertEqual((r, len(calls), asked), ('Something odd', 1, 0))
        r, calls, asked = go(x, '[twitter] 1: timed out', 'bad')
        self.assertEqual((len(calls), asked), (1, 0))                                                # 没连上网：不用问，也不多试
        r, calls, asked = go('https://www.twitch.tv/videos/1', '[twitch:vod] 1: Unable to download JSON metadata: HTTP Error 401: Unauthorized (caused by <HTTPError 401>)', 'bad')
        self.assertEqual((r, len(calls), asked), ({'id': 'ok'}, 2, 1))                               # 「Unable to download」后面写着 401：不是网络问题
        self.assertEqual(go(x, denied, 'bad', second='[twitter] 1: No video could be found in this tweet')[0], '[twitter] 1: No video could be found in this tweet')

    def test_which_site(self):
        for url, key in (('https://t.co/abc', 'x.com'), ('https://twitter.com/a/status/1', 'x.com'), ('https://youtu.be/a', 'youtube.com'), ('https://b23.tv/a', 'bilibili.com'),
                         ('https://xhslink.com/a', 'xiaohongshu.com'), ('https://xhslink.cn/o/a', 'xiaohongshu.com'), ('https://weixin.qq.com/sph/A', 'tencent.com'), ('https://www.google.com/', 'google.com'),
                         ('https://box.com.cn/v', 'box.com.cn'), ('https://a.b.co.uk/v', 'b.co.uk'), ('', ''), ('不是网址', '')):
            self.assertEqual(self.lc.key_of(url), key, url)

    def test_aliases_and_cookie_keys(self):
        sys.path.insert(0, BRIDGE)
        import android_bridge as bridge
        for host, key in [('v.a.co.uk', 'a.co.uk'), ('v.b.com.cn', 'b.com.cn'), ('v.a.org.uk', 'a.org.uk'),
                          ('www.twitter.com', 'x.com'), ('short.b23.tv', 'bilibili.com'),
                          ('a.rednote.com', 'xiaohongshu.com'), ('notrednote.com', 'notrednote.com'),
                          ('xhslink.cn', 'xiaohongshu.com'), ('t.co', 'x.com'), ('www.youtu.be', 'youtube.com')]:
            with self.subTest(host=host):
                self.assertEqual(self.lc.key_of('https://' + host + '/v'), key)
                self.assertEqual(bridge._site_of('.' + host.upper()), key)

    def test_reimport_split_site_preserves_legacy_neighbors(self):
        from app import core, secure_store
        from app.core import cookies as sources
        from pathlib import Path
        sys.path.insert(0, BRIDGE)
        self.addCleanup(sys.path.pop, 0)
        import android_bridge as bridge

        def row(site, value):
            return f'.{site}.co.uk\tTRUE\t/\tFALSE\t0\tmarker\t{value}\n'
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(core, 'COOKIE_DIR', tmp),
            mock.patch.object(bridge, '_core', core),
            mock.patch.object(secure_store, '_backend', (bytes, bytes)),
            mock.patch.object(secure_store, '_cookie_cache', {}),
            mock.patch.object(sources.bilibili, 'load_cookies', return_value=[]),
        ):
            folder = Path(tmp)
            legacy = str(folder / 'co.uk.bin')
            own = folder / 'mine.mp4'
            neighbor = folder / 'other.task'
            for p in [own, neighbor]:
                p.write_bytes(p.name.encode())
            secure_store.save_cookies(legacy, secure_store.parse_cookies(row('a', 'old') + row('b', 'keep')))
            src = folder / 'demo.input'
            src.write_text(row('a', 'new'), encoding='utf-8')
            def loaded():
                return [(c.domain, c.value) for c in sources.folder_cookies() if c.name == 'marker']
            before = Path(legacy).read_bytes()
            with mock.patch.object(secure_store, 'save_cookies', side_effect=OSError('test')):
                with self.assertRaises(OSError):
                    bridge.cookies_import(str(src))
            self.assertEqual(Path(legacy).read_bytes(), before)
            self.assertIn('imported', bridge.cookies_import(str(src)))
            self.assertCountEqual(loaded(), [('.a.co.uk', 'new'), ('.b.co.uk', 'keep')])
            bridge.cookies_clear('a.co.uk')
            self.assertEqual(loaded(), [('.b.co.uk', 'keep')])
            for p in [own, neighbor]:
                self.assertEqual(p.read_bytes(), p.name.encode())
            self.assertEqual(src.read_text(encoding='utf-8'), row('a', 'new'))

    def test_external_preview_and_atomic_import(self):
        from pathlib import Path
        from app import secure_store
        sys.path.insert(0, BRIDGE)
        self.addCleanup(sys.path.pop, 0)
        import android_bridge as bridge
        login = bridge._part_login

        def row(site, value):
            return f'.{site}.example\tTRUE\t/\tFALSE\t0\tmarker\t{value}\n'
        with (tempfile.TemporaryDirectory() as tmp, mock.patch.object(core, 'COOKIE_DIR', tmp),
              mock.patch.object(bridge, '_core', core), mock.patch.object(secure_store, '_backend', (bytes, bytes)),
              mock.patch.object(secure_store, '_cookie_cache', {})):
            base = Path(tmp)
            for key in ('one', 'keep'):
                secure_store.save_cookies(str(base / (key + '.example.bin')), secure_store.parse_cookies(row(key, 'old')))
            source = base / 'sent.data'
            raw = row('one', 'fake-new') + row('two', 'fake-new')
            source.write_text(raw, encoding='utf8')
            (base / 'user.mp4').write_bytes(b'keep')
            def snapshot():
                return {p.name: p.read_bytes() for p in base.iterdir() if p.is_file()}
            before = snapshot()
            save = secure_store.save_cookies
            def fail_second(path, jar):
                if path.endswith('two.example.bin'):
                    raise OSError('test')
                save(path, jar)
            with mock.patch.object(secure_store, 'save_cookies', side_effect=fail_second), self.assertRaises(OSError):
                bridge.cookies_import(str(source))
            self.assertEqual(snapshot(), before)
            preview = bridge.cookies_preview(raw)
            self.assertNotIn('fake-new', preview)
            rows = json.loads(preview)['choices']
            self.assertEqual([(r['site'], r['replace']) for r in rows], [('one.example', True), ('two.example', False)])
            self.assertIn('error', bridge.cookies_preview('not a file'))
            for choices in ([], [{'site': 'other.example'}]):
                self.assertIn('error', bridge.cookies_accept(raw, json.dumps(choices)))
            self.assertEqual(snapshot(), before)
            with mock.patch.object(secure_store, 'save_cookies', side_effect=fail_second):
                self.assertIn('error', bridge.cookies_accept(raw, json.dumps(rows)))
            self.assertEqual(snapshot(), before)
            rows = json.loads(bridge.cookies_preview(raw))['choices']
            result = bridge.cookies_accept(raw, json.dumps(rows[:1]))
            self.assertEqual(json.loads(result)['imported'], ['one.example'])
            after = snapshot()
            self.assertIn(b'fake-new', after['one.example.bin'])
            self.assertEqual(after | {'one.example.bin': before['one.example.bin']}, before)
            self.assertIn('error', bridge.cookies_accept(raw, json.dumps(rows)))
            self.assertEqual(snapshot(), after)
            rows = json.loads(bridge.cookies_preview(raw))['choices']
            with mock.patch.object(login, 'cookies_status', side_effect=OSError('test')):
                self.assertIn('error', bridge.cookies_accept(raw, json.dumps(rows[1:])))
            self.assertEqual(snapshot(), after)
            rows = json.loads(bridge.cookies_preview(raw))['choices']
            with mock.patch.object(Path, 'touch', side_effect=OSError('full')) as touch:
                self.assertIn('error', bridge.cookies_accept(raw, json.dumps(rows[1:])))
                touch.assert_called_once()
            self.assertEqual(snapshot(), after)
            rows = json.loads(bridge.cookies_preview(raw))['choices']
            self.assertIn('imported', json.loads(bridge.cookies_accept(raw, json.dumps(rows[:1]))))
            after = snapshot()
            pending = base / '.pending-import'
            pending.mkdir()
            (pending / 'other.task').write_bytes(b'keep')
            login.recover_import()
            self.assertEqual((pending / 'other.task').read_bytes(), b'keep')
            rows = json.loads(bridge.cookies_preview(raw))['choices']
            self.assertIn('imported', json.loads(bridge.cookies_accept(raw, json.dumps(rows[:1]))))
            self.assertEqual((pending / 'other.task').read_bytes(), b'keep')
            after = snapshot()
            pending.rename(base / 'previous')
            pending.mkdir()
            (pending / '.owned').touch()
            (pending / 'pending').write_text(json.dumps([('one.example', True), ('two.example', False)]), encoding='utf8')
            (pending / 'one.example.bin').write_bytes(after['one.example.bin'])
            (pending / 'neighbor').write_bytes(b'keep')
            for key in ['one', 'two']:
                (base / (key + '.example.bin')).write_bytes(b'interrupted')
            login.recover_import()
            login.recover_import()
            self.assertEqual((pending / 'neighbor').read_bytes(), b'keep')
            self.assertEqual(snapshot(), after)

    def test_sibling_sites_keep_their_files(self):
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        from app import secure_store
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            src = folder / 'demo.txt'
            src.write_text('.a.co.uk\tTRUE\t/\tFALSE\t0\tmarker\tnew\n', encoding='utf-8')
            others = {folder / k: k.encode() for k in ('b.co.uk.bin', 'co.uk.bin', 'other.task', 'user.mp4')}
            for path, old in others.items():
                path.write_bytes(old)
            def save(path, cookies):
                Path(path).write_bytes(b'new')
            with mock.patch.object(b, '_core', mock.Mock(COOKIE_DIR=tmp)), mock.patch.object(secure_store, 'save_cookies', save), \
                    mock.patch.object(b._part_login, 'cookies_status', return_value='{}'):
                self.assertIn('imported', b.cookies_import(str(src)))
            self.assertEqual({p: p.read_bytes() for p in others}, others)
            self.assertEqual((folder / 'a.co.uk.bin').read_bytes(), b'new')

    def test_same_table_everywhere(self):
        """电脑版的登录页、手机版 Kotlin 里的网站，认「已登录」用的 Cookie 要和 login_check.SITES 一致"""
        from app import site_login
        for s in site_login.SITES:
            self.assertEqual((s.name, s.domains, s.names), self.lc.SITES[s.key])
        root = ROOT
        with open(os.path.join(root, 'android', 'app', 'src', 'main', 'java', 'com', 'videodl', 'app', 'SiteLoginActivity.kt'), encoding='utf-8') as f:
            found = re.findall(r'LoginSite\("([\w.]+)", "([^"]+)", "[^"]+", listOf\(([^)]*)\), listOf\(([^)]*)\)', f.read())
        self.assertGreaterEqual(len(found), 5)
        for key, name, domains, names in found:
            self.assertEqual((name, tuple(re.findall(r'"([^"]+)"', domains)), tuple(re.findall(r'"([^"]+)"', names))), self.lc.SITES[key])


@unittest.skipUnless(os.name == 'nt', '只有 Windows 电脑版有内置浏览器')
class LoginBrowserTest(unittest.TestCase):
    """登录网站用哪个浏览器（#20）：每个浏览器一个配置目录，每个网站记住是用哪个登录的"""

    def setUp(self):
        from app import browser, site_login
        self.b, self.sl = browser, site_login
        self.box = tempfile.mkdtemp(prefix='vd_lb_')
        self.have = [('Edge', 'e'), ('Chrome', 'c')]
        self.cookies, self.read = {}, []

        def read(name=''):
            self.read.append(name)
            if isinstance(self.cookies.get(name), Exception):
                raise self.cookies[name]
            return self.cookies.get(name) or []
        for target, name, value in ((browser, 'PROFILE_DIR', os.path.join(self.box, 'browser')), (browser, 'installed', lambda: list(self.have)),
                                    (browser, 'read_cookies', read), (site_login, 'COOKIE_DIR', os.path.join(self.box, 'cookies')),
                                    (site_login, 'META_PATH', os.path.join(self.box, 'cookies', 'sites.json')), (site_login, '_meta', None),
                                    (browser, '_prefer', '')):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.box, True)

    def test_choice(self):
        b = self.b
        self.assertEqual(b.find_browser(), ('e', 'Edge'))
        b.prefer('Chrome')
        self.assertEqual((b.find_browser(), b.find_browser('Edge')), (('c', 'Chrome'), ('e', 'Edge')))
        b.prefer('Brave')                   # 选了以后又卸载了：用第一个装了的
        self.assertEqual(b.find_browser(), ('e', 'Edge'))
        b.prefer('Firefox')                 # 不认识的当成自动
        self.assertEqual(b._prefer, '')
        self.have = []
        self.assertEqual(b.find_browser(), (None, ''))

    def test_profiles(self):
        """Cookie 是浏览器各自加密的：不能换一个浏览器打开同一个目录"""
        b = self.b
        self.assertEqual((b.owner(), b.profile_dir('Chrome')), ('', b.PROFILE_DIR))         # 全新的：谁先用归谁
        self.assertEqual(b._make_profile('Chrome'), b.PROFILE_DIR)
        self.assertEqual((b.owner(), b.profile_dir('Chrome'), b.profile_dir('Edge')), ('Chrome', b.PROFILE_DIR, b.PROFILE_DIR + '-edge'))
        b._make_profile('Edge')
        self.assertEqual((b.owner(), b.used('Chrome')), ('Chrome', False))
        os.makedirs(os.path.join(b.PROFILE_DIR, 'Default'))
        self.assertEqual((b.used('Chrome'), b.used('Edge')), (True, False))

    def test_old_profile(self):
        """以前的版本没有记是哪个浏览器的：那时自动挑 Edge，没有 Edge 才是 Chrome。登录信息不能丢"""
        b = self.b
        os.makedirs(os.path.join(b.PROFILE_DIR, 'Default'))
        self.assertEqual((b.owner(), b.profile_dir('Edge'), b.profile_dir('Brave')), ('Edge', b.PROFILE_DIR, b.PROFILE_DIR + '-brave'))
        self.have = [('Chrome', 'c'), ('Brave', 'x')]
        self.assertEqual((b.owner(), b.profile_dir('Chrome')), ('Chrome', b.PROFILE_DIR))

    def test_refresh(self):
        """刷新登录信息：每个网站从登录它的那个浏览器里读；换了设置、有一个浏览器打不开，都不影响别的"""
        sl, b = self.sl, self.b
        os.makedirs(os.path.join(b.PROFILE_DIR, 'Default'))
        c = lambda domain, value: {'name': 'n', 'value': value, 'domain': domain, 'path': '/'}
        saved = {}
        with mock.patch.object(sl.secure_store, 'save_cookies', lambda path, cs: saved.__setitem__(os.path.basename(path), [x.value for x in cs]) or
                               (os.makedirs(os.path.dirname(path), exist_ok=True), open(path, 'w').close())):
            sl.save(sl.get('x.com'), [c('.x.com', 'old')])                                  # 旧版本存的：没记浏览器
            sl._meta['sites']['x.com'].pop('browser')
            sl.save(sl.get('vimeo.com'), [c('.vimeo.com', 'old')], 'Chrome')
            self.assertEqual((sl.browser_of('x.com'), sl.browser_of('vimeo.com'), sl.browser_of('tiktok.com')), ('Edge', 'Chrome', ''))
            self.assertEqual((sl.browser_for('https://vimeo.com/1'), sl.browser_for('https://www.tiktok.com/@a')), ('Chrome', ''))
            b.prefer('Brave')
            self.cookies = {'Edge': [c('.x.com', 'new-e'), c('.vimeo.com', '错的')], 'Chrome': [c('.vimeo.com', 'new-c')]}
            self.assertTrue(sl.refresh(True))
            self.assertEqual((self.read, saved), (['Edge', 'Chrome'], {'site_x.com.bin': ['new-e'], 'site_vimeo.com.bin': ['new-c']}))
            self.cookies = {'Edge': b.BrowserError('打不开'), 'Chrome': [c('.vimeo.com', 'newer')]}
            self.assertTrue(sl.refresh(True))
            self.assertEqual(saved, {'site_x.com.bin': ['new-e'], 'site_vimeo.com.bin': ['newer']})
            self.cookies = {'Edge': b.BrowserError('打不开'), 'Chrome': b.BrowserError('打不开')}
            self.assertRaises(b.BrowserError, sl.refresh, True)
            self.assertEqual((sl.browser_of('x.com'), sl.browser_of('vimeo.com')), ('Edge', 'Chrome'))


class YouTubeLoginTest(unittest.TestCase):
    """YouTube 登录以后要算 JS 验证：算不出来时不带登录再试一次；手机的 JS 引擎缺的函数自己补"""

    def run_extract(self, url, error, login=True, second=None):
        calls = []

        class Ydl:
            urlopen, params = None, {}

            def __init__(self, opts):
                self.cookiejar = http.cookiejar.CookieJar()
                if login:
                    for d in ('.youtube.com', '.google.com', '.bilibili.com'):
                        self.cookiejar.set_cookie(http.cookiejar.Cookie(0, 'SID', 'v', None, False, d, True, True, '/', True, True, 9e9, False, '', '', {}))
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def sanitize_info(self, info):
                return info

            def extract_info(self, u, download):
                have = sorted(c.domain for c in self.cookiejar)
                calls.append(have)
                if '.youtube.com' in have or not login:
                    raise RuntimeError(error)
                if second:
                    raise RuntimeError(second)
                return {'id': 'ok'}

        real_yt, real_folder = core.yt, core.folder_cookies
        core.yt = lambda: type('M', (), {'YoutubeDL': staticmethod(lambda o, auto_init=False: Ydl(o)),
                                         'extractors': type('E', (), {'register': staticmethod(lambda y: None)})})
        core.folder_cookies = lambda: []
        try:
            return core.extract({}, url, log=lambda *a: None), calls
        except RuntimeError as e:
            return str(e), calls
        finally:
            core.yt, core.folder_cookies = real_yt, real_folder

    @needs('yt_dlp')
    def test_retry_without_login(self):
        none = 'ERROR: [youtube] x: Requested format is not available. Use --list-formats'
        r, calls = self.run_extract('https://www.youtube.com/watch?v=x', none)
        self.assertEqual(r, {'id': 'ok'})
        self.assertEqual(calls, [['.bilibili.com', '.google.com', '.youtube.com'], ['.bilibili.com']])     # 只去掉 YouTube 的，别的网站不动
        r, calls = self.run_extract('https://www.youtube.com/watch?v=x', none, second='Private video')
        self.assertEqual((r, len(calls)), (none, 2))                # 不登录也不行：报原来的错
        r, calls = self.run_extract('https://www.youtube.com/watch?v=x', none, login=False)
        self.assertEqual(len(calls), 1)
        r, calls = self.run_extract('https://www.youtube.com/watch?v=x', 'Video unavailable')
        self.assertEqual(len(calls), 1)
        r, calls = self.run_extract('https://www.bilibili.com/video/x', none)
        self.assertEqual(len(calls), 1)

    @needs_program('node')
    def test_v8_head(self):
        node = PROGRAMS['node']
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        code = b.v8_script('''
            const a = {n: 1, s: "x", nil: null, list: [1, [2, 3]], r: /a+/gi, m: new Map([["k", {v: 1}]]), u: undefined};
            a.self = a;
            const c = structuredClone(a);
            c.list[1].push(4); c.m.get("k").v = 2;
            let bad = "";
            try { structuredClone({f: function () {}}); } catch (e) { bad = e.message; }
            console.log(JSON.stringify([a.list, c.list, a.m.get("k").v, c.self === c, c !== a, c.r.source + c.r.flags, "u" in c, bad, structuredClone(5)]));
            console.warn("不算结果");
        ''')
        path = os.path.join(_TMP, 'v8.js')
        with open(path, 'w', encoding='utf-8') as f:
            f.write('const vm = require("vm");\nconst ctx = vm.createContext(Object.create(null));\n'
                    f'process.stdout.write(String(vm.runInContext({json.dumps(code)}, ctx)));')
        r = subprocess.run([node, path], capture_output=True)
        self.assertEqual(json.loads(r.stdout or b'null'),
                         [[1, [2, 3]], [1, [2, 3, 4]], 1, True, True, 'a+gi', True, 'DataCloneError', 5], r.stderr.decode('utf-8', 'replace')[-400:])


class PhoneLoginExpiryTest(unittest.TestCase):
    """手机版设置里「网站登录信息」那行的「已过期」：只看表示已登录的 Cookie，别的 Cookie 过期了不算"""

    def test_only_login_cookies_count(self):
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        now = int(time.time())
        old, later = now - 600, now + 86400

        def jar(**kw):
            return [types.SimpleNamespace(name=n, expires=e) for n, e in kw.items()]
        self.assertEqual(b._login_expires('xiaohongshu.com', jar(acw_tc=old, web_session=later)), later)    # 统计用的过期了，登录还在
        self.assertEqual(b._login_expires('xiaohongshu.com', jar(acw_tc=later, web_session=old)), old)      # 登录真的过期了
        # 不认识的网站：看不出来，不说过期；全部过期很久了才说
        self.assertGreater(b._login_expires('example.com', jar(acw_tc=old)), now)
        self.assertEqual(b._login_expires('example.com', jar(token=None)), 0)
        self.assertLess(b._login_expires('zhihu.com', jar(z_c0=now - 90 * 86400, _xsrf=now - 60 * 86400)), now)
        self.assertEqual(b._login_expires('twitter.com', jar(auth_token=old, guest_id=later)), old)         # 就是 x.com
        self.assertEqual(b._login_expires('youtube.com', jar(SID=-1, SAPISID=old)), old)                    # -1 = 没写期限
        self.assertEqual(b._login_expires('youtube.com', jar(YSC=old, SAPISID=later)), later)
