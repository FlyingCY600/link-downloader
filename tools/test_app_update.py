"""app_update 的单元测试：用伪造的 GitHub 发布信息检查版本比较、安装包选择和发布说明的分组。

运行：.venv\\Scripts\\python.exe tools\\test_app_update.py
"""
import hashlib
import http.server
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import app_update, fastdl  # noqa: E402

NOTES = '''一段开头的话。

## 更新内容

### 修复
- 修了 **一个** 问题
- [安卓版] 只有手机上才有的修复
### 新功能
- 自动准备 YouTube 组件（`deno.exe`）
- [电脑版] 内置浏览器登录
  这是上一条的续行
- 【安卓版】网页登录
### 改进
* 滚动更顺了

## 下载
- LinkDownloader-9.9.9-windows-setup.exe
'''


def release(body=NOTES, version='9.9.9', digest='sha256:' + 'ab' * 32):
    def asset(name, size):
        return {'name': name, 'size': size, 'browser_download_url': f'https://example.invalid/{name}', 'digest': digest}
    return {'html_url': 'https://example.invalid/release', 'published_at': '2026-11-10T08:00:00Z', 'body': body,
            'assets': [asset(f'LinkDownloader-{version}-windows.zip', 200), asset(f'LinkDownloader-{version}-windows-setup.exe', 100),
                       asset('LinkDownloader-2.1.1-android.apk', 50), asset('notes.txt', 1)]}


class ParseRelease(unittest.TestCase):
    def test_newer_windows_prefers_setup(self):
        rel = app_update.parse_release(release(), 'windows', '2.4.1')
        self.assertEqual(rel['version'], '9.9.9')
        self.assertTrue(rel['download'].endswith('-windows-setup.exe'))
        self.assertEqual((rel['size'], rel['digest'], rel['published']), (100, 'ab' * 32, '2026-11-10T08:00:00Z'))

    def test_not_newer(self):
        self.assertIsNone(app_update.parse_release(release(), 'windows', '9.9.9'))
        self.assertIsNone(app_update.parse_release(release(), 'windows', '10.0'))
        self.assertIsNone(app_update.parse_release(release(), 'android', '2.1.1'))     # 这次发布里安卓版没变

    def test_each_platform_has_own_version(self):
        self.assertEqual(app_update.parse_release(release(), 'android', '2.0.0')['version'], '2.1.1')

    def test_version_compare_is_numeric(self):
        self.assertIsNotNone(app_update.parse_release(release(version='2.10.0'), 'windows', '2.9.0'))
        self.assertIsNone(app_update.parse_release(release(version='2.5.0'), 'windows', '2.5.0'))

    def test_no_digest(self):
        self.assertEqual(app_update.parse_release(release(digest=None), 'windows', '1.0')['digest'], '')

    def test_malformed_digest_is_missing(self):
        for digest in ('sha256:BAD', 'sha256:' + 'z' * 64, 'sha256:' + '0' * 65, 123):
            with self.subTest(digest=digest):
                rel = app_update.parse_release(release(digest=digest), 'windows', '1.0')
                self.assertEqual((rel['digest'], rel['zip_digest']), ('', ''))

    def test_mirror_uses_digest_for_its_asset(self):
        data = release()
        for item in data['assets']:
            if item['name'].endswith('.zip'):
                item['digest'] = None
        info = app_update.parse_release(data, 'windows', '1.0')
        self.assertTrue(info['digest'])
        self.assertEqual(info.get('zip_digest'), '')
        self.assertEqual(app_update.parse_release(release(), 'windows', '1.0')['zip_digest'], 'ab' * 32)

    def test_mirror(self):
        """镜像的地址 = 根地址 + 附件的文件名（镜像上的文件和 GitHub 上的同名）"""
        rel = app_update.parse_release(release(), 'windows', '2.4.1')
        self.assertEqual(rel['mirror'], 'https://dl.moyerzhang.com/LinkDownloader-9.9.9-windows-setup.exe')
        self.assertEqual(rel['mirror_zip'], 'https://dl.moyerzhang.com/LinkDownloader-9.9.9-windows.zip')
        rel = app_update.parse_release(release(), 'android', '2.0.0')
        self.assertEqual((rel['mirror'], rel['mirror_zip']), ('https://dl.moyerzhang.com/LinkDownloader-2.1.1-android.apk', ''))

    def test_mirror_without_zip(self):
        """这次发布没有免安装版：不编一个打不开的地址"""
        data = release()
        data['assets'] = [a for a in data['assets'] if not a['name'].endswith('.zip')]
        self.assertEqual(app_update.parse_release(data, 'windows', '2.4.1')['mirror_zip'], '')


class ParseNotes(unittest.TestCase):
    def test_groups_in_fixed_order_and_platform_filter(self):
        got = app_update.parse_notes(NOTES, 'windows')
        self.assertEqual([g['title'] for g in got], ['新功能', '改进', '修复'])
        self.assertEqual(got[0]['items'], ['自动准备 YouTube 组件（`deno.exe`）', '内置浏览器登录 这是上一条的续行'])
        self.assertEqual(got[1]['items'], ['滚动更顺了'])
        self.assertEqual(got[2]['items'], ['修了 **一个** 问题'])

    def test_android_sees_its_own(self):
        got = app_update.parse_notes(NOTES, 'android')
        self.assertEqual(got[0]['items'], ['自动准备 YouTube 组件（`deno.exe`）', '网页登录'])
        self.assertEqual(got[2]['items'], ['修了 **一个** 问题', '只有手机上才有的修复'])

    def test_download_section_is_not_included(self):
        text = str(app_update.parse_notes(NOTES, 'windows'))
        self.assertNotIn('setup.exe', text)
        self.assertNotIn('开头的话', text)

    def test_fallback_plain_list(self):
        got = app_update.parse_notes('## 更新内容\n- 第一条\n- 第二条\n\n## 别的\n- 不要', 'windows')
        self.assertEqual(got, [{'title': '', 'items': ['第一条', '第二条']}])

    def test_fallback_without_heading(self):
        got = app_update.parse_notes('修了几个问题\n- 甲\n- 乙', 'android')
        self.assertEqual(got, [{'title': '', 'items': ['修了几个问题', '甲', '乙']}])

    def test_empty(self):
        self.assertEqual(app_update.parse_notes('', 'windows'), [])
        self.assertEqual(app_update.parse_notes(None, 'windows'), [])

    def test_group_only_for_other_platform_is_dropped(self):
        got = app_update.parse_notes('## 更新内容\n### 新功能\n- [安卓版] 手机的\n### 修复\n- 通用的', 'windows')
        self.assertEqual(got, [{'title': '修复', 'items': ['通用的']}])


class DownloadInstaller(unittest.TestCase):
    """应用内更新：校验通过才留下文件；校验不通过、没有校验值都不留文件（也就不会被运行）。"""

    @classmethod
    def setUpClass(cls):
        cls.payload = os.urandom(1 << 20)
        cls.connect = threading.Event()         # /stuck：放行之前一直不回答
        cls.rest = threading.Event()            # /half：放行之前只给一半；/slow：每秒 20 KB，直到放行

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.startswith('/stuck'):
                    cls.connect.wait(20)
                self.send_response(200)
                self.send_header('Content-Length', str(len(cls.payload)))
                self.end_headers()
                n = len(cls.payload) // 2 if self.path.startswith('/half') else 0
                try:
                    while self.path.startswith('/slow') and not cls.rest.wait(0.05):
                        self.wfile.write(cls.payload[n:n + 1024])
                        n += 1024
                    self.wfile.write(cls.payload[:n] if self.path.startswith('/half') else b'')
                    if self.path.startswith('/half'):
                        cls.rest.wait(20)
                    self.wfile.write(cls.payload[n:])
                except OSError:                 # 那边取消了
                    pass

            def log_message(self, *a):
                pass
        cls.srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), H)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = f'http://127.0.0.1:{cls.srv.server_port}/LinkDownloader-9.9.9-windows-setup.exe'

    @classmethod
    def tearDownClass(cls):
        cls.connect.set()
        cls.rest.set()
        cls.srv.shutdown()
        cls.srv.server_close()

    def start(self, path, folder, cancelled=None):
        """在后台下载；返回 (线程, 结果列表)"""
        rel = dict(self.rel(hashlib.sha256(self.payload).hexdigest()), download=f'http://127.0.0.1:{self.srv.server_port}{path}')
        got = []

        def work():
            try:
                got.append(app_update.download_installer(rel, folder, cancelled=cancelled))
            except BaseException as e:  # noqa: BLE001
                got.append(e)
        t = threading.Thread(target=work, daemon=True)
        t.start()
        return t, got

    def rel(self, digest):
        return {'download': self.url, 'name': 'LinkDownloader-9.9.9-windows-setup.exe', 'digest': digest, 'size': len(self.payload)}

    def test_good_digest(self):
        with tempfile.TemporaryDirectory() as d:
            seen = []
            path = app_update.download_installer(self.rel(hashlib.sha256(self.payload).hexdigest()), d, seen.append)
            with open(path, 'rb') as f:
                self.assertEqual(f.read(), self.payload)
            self.assertEqual(seen[-1], 1.0)

    def test_bad_digest_leaves_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(RuntimeError):
                app_update.download_installer(self.rel('00' * 32), d)
            self.assertEqual(os.listdir(d), [])

    def test_missing_digest_refuses(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(RuntimeError):
                app_update.download_installer(self.rel(''), d)
            self.assertEqual(os.listdir(d), [])

    def test_reuses_verified_file(self):
        """下载完选了「稍后安装」：下次点「下载并安装」直接用已经下好、校验对得上的文件。"""
        with tempfile.TemporaryDirectory() as d:
            rel = self.rel(hashlib.sha256(self.payload).hexdigest())
            path = app_update.download_installer(rel, d)
            again = app_update.download_installer(dict(rel, download='http://127.0.0.1:9/unreachable'), d)
            self.assertEqual(again, path)

    def test_stale_file_is_replaced(self):
        with tempfile.TemporaryDirectory() as d:
            rel = self.rel(hashlib.sha256(self.payload).hexdigest())
            with open(os.path.join(d, rel['name']), 'wb') as f:
                f.write(b'half downloaded or tampered')
            path = app_update.download_installer(rel, d)
            with open(path, 'rb') as f:
                self.assertEqual(f.read(), self.payload)

    def test_cancel_leaves_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(InterruptedError):
                app_update.download_installer(self.rel(hashlib.sha256(self.payload).hexdigest()), d, cancelled=lambda: True)
            self.assertEqual(os.listdir(d), [])

    def test_cancel_while_slow(self):
        """网速很慢（几 KB 几 KB 地来）时取消：马上停，不用等攒够一大块。"""
        with tempfile.TemporaryDirectory() as d:
            self.rest.clear()
            stop = threading.Event()
            t, got = self.start('/slow', d, stop.is_set)
            for _ in range(200):
                if os.listdir(d):
                    break
                time.sleep(0.01)
            stop.set()
            t.join(3)
            self.rest.set()
            self.assertTrue(got, '取消以后 3 秒还没停')
            self.assertIsInstance(got[0], InterruptedError)
            self.assertEqual(os.listdir(d), [])

    def test_two_downloads_at_once(self):
        """GitHub 卡在连接上，取消后换成镜像：旧的那次这时才连上，不能弄坏、也不能删掉新下的那一份。"""
        with tempfile.TemporaryDirectory() as d:
            self.connect.clear()
            self.rest.clear()
            old, old_got = self.start('/stuck', d, lambda: True)        # 已经点了取消，线程还卡着
            new, new_got = self.start('/half', d)
            for _ in range(200):
                if os.listdir(d):
                    break
                time.sleep(0.01)
            time.sleep(0.2)
            self.connect.set()
            old.join(5)
            self.rest.set()
            new.join(5)
            self.assertIsInstance(old_got[0], InterruptedError)
            self.assertIsInstance(new_got[0], str, new_got)
            with open(new_got[0], 'rb') as f:
                self.assertEqual(f.read(), self.payload)
            self.assertEqual(os.listdir(d), [os.path.basename(new_got[0])])

    def test_late_failure_keeps_finished_file(self):
        """镜像已经下好了，旧的那次这时才失败：不能把好的那份删掉。"""
        with tempfile.TemporaryDirectory() as d:
            path = app_update.download_installer(self.rel(hashlib.sha256(self.payload).hexdigest()), d)
            with self.assertRaises(Exception):
                app_update.download_installer(dict(self.rel('00' * 32), download='http://127.0.0.1:9/unreachable'), d)
            self.assertTrue(os.path.isfile(path))

    def test_only_setup_exe(self):
        with tempfile.TemporaryDirectory() as d:
            rel = dict(self.rel(hashlib.sha256(self.payload).hexdigest()), name='LinkDownloader-9.9.9-windows.zip')
            with self.assertRaises(RuntimeError):
                app_update.download_installer(rel, d)


class DownloadPackage(unittest.TestCase):
    """安卓版应用内更新：GitHub 和镜像哪个快用哪个，断了换另一个、从断的地方接着下；核对不通过不留文件。"""
    NAME = 'LinkDownloader-9.9.9-android.apk'

    def setUp(self):
        test = self
        self.payload = os.urandom(6 << 20)
        self.asked = []                 # 来过的请求：(路径, 给了多少字节)
        self.starts = []                # 要数据的请求从哪个字节开始要（不算只问文件多大的）
        self.dead = set()               # 这些路径回 404
        self.slow = set()               # 这些路径每 50 毫秒给 2 KB（大约 40 KB/s）
        self.signed_ok = threading.Event()      # GitHub 跳转过去的地址还有没有效
        self.signed_ok.set()
        self.ttl = 0                    # 跳转过去的地址过这么多秒就失效（0 = 一直有效）
        self.limit = 0                  # 每个请求给这么多字节就断开（0 = 不断）
        self.pace = 0.0                 # 每给 64 KB 歇多久（本机太快，来不及在半路做什么）
        self.drop = 0                   # 接下来这么多个请求不回答，直接断开（像断网）
        self.busy = 0                   # 接下来这么多个请求回 503（服务器临时出错）
        self.login = False              # 不管要什么都给一个登录网页（公共 Wi-Fi）
        self.enterContext(mock.patch.object(app_update, 'RETRY_WAITS', (0.1, 0.1, 0.1)))

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def do_GET(self):
                path = self.path.split('?')[0]
                if test.drop > 0:
                    test.drop -= 1
                    self.close_connection = True
                    return
                if test.busy > 0 or test.login:
                    test.busy -= 1
                    body = b'<!DOCTYPE html><html>login</html>'
                    self.send_response(200 if test.login else 503)
                    self.send_header('Content-Type', 'text/html; charset=utf-8')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if path == '/gh/' + test.NAME:          # GitHub：跳转到带签名的地址，过一阵子就失效
                    self.send_response(302)
                    self.send_header('Location', f'/signed/{test.NAME}?t={time.monotonic()}')
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                old = path.startswith('/signed/') and test.ttl and time.monotonic() - float(self.path.split('?t=')[1]) > test.ttl
                if path in test.dead or old or path.startswith('/signed/') and not test.signed_ok.is_set():
                    test.asked.append((path, -1))
                    self.send_error(404 if path in test.dead else 403)
                    return
                total = len(test.payload)
                a, b = 0, total - 1
                rng = self.headers.get('Range')
                if rng:
                    a, b = rng[6:].split('-')
                    a, b = int(a), min(int(b or total - 1), total - 1)
                    if b > a:
                        test.starts.append(a)
                self.send_response(206 if rng else 200)
                self.send_header('Content-Type', 'application/vnd.android.package-archive')
                self.send_header('Content-Length', str(b - a + 1))
                if rng:
                    self.send_header('Content-Range', f'bytes {a}-{b}/{total}')
                self.end_headers()
                sent = 0
                slow = any(path.startswith(p) for p in test.slow)
                try:
                    while a <= b and not (test.limit and sent >= test.limit):
                        block = test.payload[a:min(b + 1, a + (2048 if slow else 65536), a + (test.limit - sent if test.limit else 65536))]
                        self.wfile.write(block)
                        a += len(block)
                        sent += len(block)
                        if slow or test.pace:
                            time.sleep(test.pace or 0.05)
                except OSError:
                    pass
                test.asked.append((path, sent))
                if a <= b:
                    self.close_connection = True

            def log_message(self, *a):
                pass
        self.srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f'http://127.0.0.1:{self.srv.server_port}'
        self.dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.dir.cleanup()

    def rel(self, **kw):
        return {'download': f'{self.base}/gh/{self.NAME}', 'mirror': f'{self.base}/mirror/{self.NAME}', 'name': self.NAME,
                'digest': hashlib.sha256(self.payload).hexdigest(), 'size': len(self.payload), **kw}

    def ok(self, path):
        self.assertEqual(os.path.basename(path), self.NAME)
        with open(path, 'rb') as f:
            self.assertEqual(f.read(), self.payload)
        self.assertEqual(os.listdir(self.dir.name), [self.NAME])        # 没下完的、进度文件都收拾掉了

    def served(self, prefix):
        return sum(n for p, n in self.asked if p.startswith(prefix) and n > 0)

    def half(self):
        """下到一半取消"""
        stop = threading.Event()
        self.pace = 0.05
        with self.assertRaises(InterruptedError):
            app_update.download_package(self.rel(mirror=''), self.dir.name, lambda done, *a: done > 2.5 * (1 << 20) and stop.set(),
                                        stop.is_set)
        self.pace = 0.0

    def test_good(self):
        seen, notes = [], []
        self.ok(app_update.download_package(self.rel(), self.dir.name, lambda *a: seen.append(a), note=notes.append))
        self.assertEqual(seen[-1][:2], (len(self.payload), len(self.payload)))
        self.assertEqual(notes[-1], '正在核对')
        self.assertLess(min(self.served('/signed/'), self.served('/mirror/')), len(self.payload) / 4)       # 挑好的那个下，另一个只测了一下速

    def test_mirror_has_not_synced_yet(self):
        """刚发布的几分钟里镜像上还没有：从 GitHub 下"""
        self.dead.add('/mirror/' + self.NAME)
        self.ok(app_update.download_package(self.rel(), self.dir.name))

    def test_github_unreachable(self):
        self.ok(app_update.download_package(self.rel(download='http://127.0.0.1:9/' + self.NAME), self.dir.name))
        self.assertGreaterEqual(self.served('/mirror/'), len(self.payload))

    def test_slow_github_uses_mirror(self):
        self.slow.add('/signed/')
        t0 = time.monotonic()
        self.ok(app_update.download_package(self.rel(), self.dir.name))
        self.assertLess(time.monotonic() - t0, 15)
        self.assertGreater(self.served('/mirror/'), len(self.payload) * 0.9)

    def test_signed_address_expires(self):
        """GitHub 跳转过去的地址半路失效（实测 40 分钟左右）：重新跳转一次接着下，不从头来"""
        self.limit, self.pace = 1 << 19, 0.05   # 每条连接下 512 KB 就断，逼它多连几次

        def progress(done, total, speed):
            if done > 2 << 20 and not expired:
                expired.append(done)
                self.signed_ok.clear()
                threading.Timer(0.5, self.signed_ok.set).start()
        expired = []
        self.ok(app_update.download_package(self.rel(mirror=''), self.dir.name, progress))
        self.assertTrue(expired)
        self.assertLess(self.served('/signed/'), len(self.payload) * 1.5)

    def test_signed_address_expires_again_and_again(self):
        """网很慢、连接老是断，镜像上也没有：临时地址过期好几次，每次都重新要一个接着下，不能报 403"""
        self.ttl, self.limit, self.pace = 0.6, 1 << 18, 0.05
        self.dead.add('/mirror/' + self.NAME)
        with mock.patch.object(fastdl, 'RETRY_STEP', 0.05):
            self.ok(app_update.download_package(self.rel(), self.dir.name))
        self.assertGreater(len([p for p, n in self.asked if p.startswith('/signed/') and n < 0]), 3)
        self.assertLess(self.served('/signed/'), len(self.payload) * 1.5)

    def test_cancel_then_resume(self):
        """下了一半点取消，再点下载：接着下，进度从原来的地方开始"""
        self.half()
        self.assertNotIn(self.NAME, os.listdir(self.dir.name))
        self.assertIn(0, self.starts)
        self.starts, seen = [], []
        self.ok(app_update.download_package(self.rel(mirror=''), self.dir.name, lambda *a: seen.append(a)))
        self.assertGreater(seen[0][0], 2 << 20)
        self.assertTrue(self.starts and min(self.starts) > 0, self.starts)      # 没有从头要

    def test_network_comes_back(self):
        """连不上时等一下自己接着下，不用点「重试」；一直连不上才报错"""
        self.half()
        self.drop, notes = 2, []
        self.starts.clear()
        self.ok(app_update.download_package(self.rel(mirror=''), self.dir.name, note=notes.append))
        self.assertEqual(notes.count('网络断了，等一下接着下'), 2)
        self.assertGreater(min(self.starts), 0)
        self.drop = 99
        with self.assertRaises(OSError):
            app_update.download_package(self.rel(digest='00' * 32), self.dir.name, note=notes.append)
        self.assertEqual(notes.count('网络断了，等一下接着下'), 2 + 3)

    def test_keeps_going_while_it_gets_something(self):
        """一路上断断续续的：只要两次之间下到了东西，等待的次数就重新算；一直没有进展才报错"""
        got = iter([1, 2, 3, 4, 4, 4])          # 每次断的时候一共下了多少 MB

        def run(me):
            with open(me.path, 'wb') as f:
                f.truncate(10 << 20)
            with open(me.state_path, 'w') as f:
                json.dump({'total': 10 << 20, 'segments': [[0, 10 << 20, next(got) << 20]]}, f)
            raise urllib.error.URLError('断了')
        notes = []
        with mock.patch.object(app_update, 'RETRY_WAITS', (0.01, 0.01)), mock.patch.object(fastdl.FastDownloader, 'run', run), \
                self.assertRaises(urllib.error.URLError):
            app_update.download_package(self.rel(mirror=''), self.dir.name, note=notes.append)
        self.assertEqual(notes.count('网络断了，等一下接着下'), 5)
        self.assertEqual(list(got), [])

    def test_every_connection_is_cut_early(self):
        """每条连接只给一小截就断，一小截都不到的也算断了、会等一下再试"""
        self.payload = self.payload[:1 << 20]
        self.limit = 30_000
        with mock.patch.object(fastdl, 'RETRY_STEP', 0.01):
            self.ok(app_update.download_package(self.rel(mirror=''), self.dir.name))
            self.limit, notes = 10, []
            with self.assertRaises(fastdl.Broken):
                app_update.download_package(self.rel(mirror='', digest='00' * 32), self.dir.name, note=notes.append)
        self.assertEqual(notes.count('网络断了，等一下接着下'), 3)

    def test_server_busy(self):
        """GitHub 临时出错（503）：等一下自己再试，不用点「重试」；一直这样才报错"""
        self.busy, notes = 2, []
        self.ok(app_update.download_package(self.rel(mirror=''), self.dir.name, note=notes.append))
        self.assertEqual(notes.count('网络断了，等一下接着下'), 2)
        self.busy = 1 << 30
        with self.assertRaises(urllib.error.HTTPError) as e:
            app_update.download_package(self.rel(mirror='', digest='00' * 32), self.dir.name)
        self.assertEqual(e.exception.code, 503)

    def test_wifi_login_page(self):
        """公共 Wi-Fi 的登录网页：马上说清楚，下了一半的留着；登录好以后接着下"""
        self.half()
        self.login, notes = True, []
        with self.assertRaises(fastdl.DownloadFailed) as e:
            app_update.download_package(self.rel(), self.dir.name, note=notes.append)
        self.assertEqual(str(e.exception), fastdl.PAGE_TEXT)
        self.assertNotIn('网络断了，等一下接着下', notes)
        self.login = False
        self.starts.clear()
        self.ok(app_update.download_package(self.rel(mirror=''), self.dir.name))
        self.assertGreater(min(self.starts), 0)

    def test_gone_address_fails_at_once(self):
        """两个地址都没有这个文件：等也没用，马上说"""
        self.dead.update(('/signed/' + self.NAME, '/mirror/' + self.NAME))
        notes = []
        with self.assertRaises(urllib.error.HTTPError):
            app_update.download_package(self.rel(), self.dir.name, note=notes.append)
        self.assertNotIn('网络断了，等一下接着下', notes)

    def test_cancel_while_waiting_for_network(self):
        self.drop, t0 = 99, time.monotonic()
        with mock.patch.object(app_update, 'RETRY_WAITS', (30,)), self.assertRaises(InterruptedError):
            app_update.download_package(self.rel(mirror=''), self.dir.name, cancelled=lambda: time.monotonic() - t0 > 1)
        self.assertLess(time.monotonic() - t0, 4)

    def test_cancel_while_stuck(self):
        """连不上、没有回应时点取消：马上停"""
        self.slow.add('/signed/')
        t0 = time.monotonic()
        with self.assertRaises(InterruptedError):
            app_update.download_package(self.rel(mirror=''), self.dir.name, cancelled=lambda: time.monotonic() - t0 > 1)
        self.assertLess(time.monotonic() - t0, 4)

    def test_bad_digest_leaves_nothing(self):
        with self.assertRaises(app_update.BadPackage):
            app_update.download_package(self.rel(digest='00' * 32), self.dir.name)
        self.assertEqual(os.listdir(self.dir.name), [])

    def test_damaged_half_is_thrown_away(self):
        """上次下了一半的文件坏了（存储出错）：核对不通过就删掉，再下一次就好"""
        self.half()
        part = os.path.join(self.dir.name, self.NAME + '.part')
        with open(part, 'r+b') as f:
            data = f.read()
            at = next(i for i in range(0, len(data), 4096) if data[i:i + 4096] == self.payload[i:i + 4096])     # 已经下好的一块
            f.seek(at)
            f.write(bytes(4096))
        with self.assertRaises(app_update.BadPackage):
            app_update.download_package(self.rel(mirror=''), self.dir.name)
        self.assertEqual(os.listdir(self.dir.name), [])
        self.ok(app_update.download_package(self.rel(mirror=''), self.dir.name))

    def test_github_only(self):
        """上次核对没通过：这次只从 GitHub 下，不碰镜像"""
        self.ok(app_update.download_package(self.rel(), self.dir.name, mirror=False))
        self.assertFalse([p for p, _ in self.asked if p.startswith('/mirror/')])

    def test_reuses_verified_file(self):
        path = app_update.download_package(self.rel(), self.dir.name)
        seen = []
        again = app_update.download_package(self.rel(download='http://127.0.0.1:9/x', mirror=''), self.dir.name, lambda *a: seen.append(a))
        self.assertEqual(again, path)
        self.assertEqual(seen, [(len(self.payload), len(self.payload), 0)])

    def test_refuses_without_digest_or_wrong_type(self):
        for bad in (dict(digest=''), dict(name='LinkDownloader-9.9.9-windows-setup.exe'), dict(download='')):
            with self.assertRaises(RuntimeError):
                app_update.download_package(self.rel(**bad), self.dir.name)
        self.assertEqual((os.listdir(self.dir.name), self.asked), ([], []))


if __name__ == '__main__':
    unittest.main(verbosity=1)
