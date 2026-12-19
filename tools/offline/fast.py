"""多连接直链和下载器接入。"""
import errno
import hashlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from testkit import needs
from app import core, fastdl, fragfix
from .support import _Server, _urlopen, slow_suite
from .phone import _FakeNet
from . import _TMP


@slow_suite
class FastDownloadTest(unittest.TestCase):
    def test_connect_closes_http_error(self):
        from urllib.error import HTTPError
        data = io.BytesIO(b'expired')
        error = HTTPError('https://offline.invalid', 403, 'expired', {}, data)
        with self.assertRaises(HTTPError) as got:
            fastdl.connect(mock.Mock(side_effect=error), error.url, {}, lambda: False)
        self.assertIs(got.exception, error)
        self.assertEqual(error.code, 403)
        self.assertTrue(data.closed)

    def test_read_failure_closes_response(self):
        response = mock.Mock()
        response.read.side_effect = OSError('断流')
        stop = threading.Event()
        reader = fastdl.InterruptibleResponse(response, stop.is_set)
        with self.assertRaises(OSError):
            reader.read(1)
        timer = threading.Timer(0.6, stop.set)
        timer.start()
        try:
            with self.assertRaises(ValueError):
                reader.read(1)
        finally:
            timer.cancel()
        response.read.assert_called_once()

    def test_last_write_wakes_retrying_connection(self):
        """一条连接进入退避，另一条接手并写完全部字节后，不应再等重试计时。"""
        retrying = threading.Event()
        data = b'a' * (256 * 1024) + b'b' * (256 * 1024)
        attempts = []

        def serve(h, _):
            a, b = map(int, h.headers['Range'][6:].split('-'))
            if a:
                attempts.append(a)
                if len(attempts) == 1:
                    _FakeNet.reply(h, 503)
                    return
            elif b:
                retrying.wait(3)
            body = data[a:b + 1]
            _FakeNet.reply(h, 206, body, extra=[('Content-Range', f'bytes {a}-{b}/{len(data)}')])
            h.wfile.write(body)

        errors = []

        def opener(url, headers):
            from urllib.error import HTTPError
            try:
                return _urlopen(url, headers)
            except HTTPError as exc:
                errors.append(exc)
                self.addCleanup(exc.close)
                raise

        srv = _Server(serve)
        self.addCleanup(srv.close)
        root = Path(tempfile.mkdtemp(dir=_TMP))
        (root / 'neighbor').write_bytes(b'keep')
        dl = fastdl.FastDownloader([f'http://127.0.0.1:{srv.port}/a'], {}, str(root / 'owned'), opener,
                                   connections=2, min_split=len(data) // 2)
        wait = dl._written.wait
        resumed = []

        def observe(timeout):
            if timeout != fastdl.RETRY_STEP:
                return wait(timeout)
            retrying.set()
            woke = wait(timeout)
            resumed.append(woke)
            return woke

        with mock.patch.object(fastdl, 'RETRY_STEP', 5), mock.patch.object(dl._written, 'wait', observe):
            dl.run()
        self.assertEqual(resumed, [True])
        self.assertEqual([e.closed for e in errors], [True])
        self.assertEqual((root / 'owned').read_bytes(), data)
        self.assertEqual((root / 'neighbor').read_bytes(), b'keep')
        self.assertEqual(attempts, [len(data) // 2] * 2)

    def test_last_write_wakes_idle_connections(self):
        """第二段等第一条连接闲下来才返回，合并不该再等它睡完固定的 250 毫秒。"""
        from pathlib import Path
        waiting = threading.Event()
        size = 256 * 1024
        data = b'a' * size + b'b' * size
        requests = []

        def serve(h, _):
            a, b = map(int, h.headers['Range'][6:].split('-'))
            requests.append((a, b))
            if a:
                waiting.wait(3)
            h.send_response(206)
            h.send_header('Content-Type', 'video/mp4')
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            h.wfile.write(data[a:b + 1])
        srv = _Server(serve)
        self.addCleanup(srv.close)
        path = Path(tempfile.mkdtemp(dir=_TMP)) / 'video.mp4'
        dl = fastdl.FastDownloader([f'http://127.0.0.1:{srv.port}/a'], {}, str(path), _urlopen,
                                     connections=2, min_split=size)
        claim = dl._claim

        def observe():
            result = claim()
            if result is fastdl._WAIT:
                waiting.set()
            return result
        dl._claim = observe
        with mock.patch.object(fastdl, 'time', wraps=time) as clock:
            dl.run()
        self.assertTrue(waiting.is_set())
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(dl.fetched, len(data))
        self.assertCountEqual(requests, [(0, 0), (0, size - 1), (size, len(data) - 1)])
        clock.sleep.assert_not_called()

    def test_cancel_stalled_last_bytes_releases_slot(self):
        from concurrent.futures import ThreadPoolExecutor
        from pathlib import Path
        data = b'a' * (4 * 256 * 1024) + b'last'
        stop, reached, release = (threading.Event() for _ in range(3))

        def serve(h, n):
            h.send_response(200)          # 不支持 Range，末尾不返回
            h.send_header('Content-Type', 'video/mp4')
            h.send_header('Content-Length', str(len(data)))
            h.end_headers()
            if h.path == '/a' and 'Range' not in h.headers:
                h.wfile.write(data[:-4])
                reached.set()
                release.wait(8)
                h.wfile.write(data[-4:])
            else:
                h.wfile.write(data)
        srv = _Server(serve)
        self.addCleanup(srv.close)
        root = Path(tempfile.mkdtemp(dir=_TMP))
        neighbors = [root / x for x in ('a.mp4', 'a.mp4.b.part', 'mine.txt')]
        for f in neighbors:
            f.write_bytes(b'keep')

        def run(n):
            return fastdl.download([f'http://127.0.0.1:{srv.port}/{n}'], {}, str(root / (n + '.part')),
                                   _urlopen, is_cancelled=stop.is_set if n == 'a' else None)
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                first, second = pool.submit(run, 'a'), pool.submit(run, 'b')
                self.assertTrue(reached.wait(4))
                time.sleep(0.2)
                stop.set()
                with self.assertRaises(fastdl.Cancelled):
                    first.result(timeout=2)
                self.assertTrue(Path(second.result(timeout=3)).read_bytes() == data)
                (root / 'a.part').write_bytes(b'new task')
            finally:
                release.set()
        self.assertEqual((root / 'a.part').read_bytes(), b'new task')
        self.assertTrue(all(f.read_bytes() == b'keep' for f in neighbors))

    def test_cancel_while_connecting(self):
        """连着网但是没有回应（每个地址要等 20 秒）：点了取消马上停"""
        hold = threading.Event()
        srv = _Server(lambda h, n: hold.wait(30))
        self.addCleanup(srv.close)
        self.addCleanup(hold.set)
        stop = threading.Event()
        threading.Timer(0.4, stop.set).start()
        t0 = time.monotonic()
        with self.assertRaises(fastdl.Cancelled):
            fastdl.download([f'http://127.0.0.1:{srv.port}/{i}' for i in range(4)], {}, os.path.join(tempfile.mkdtemp(dir=_TMP), 'a'),
                            _urlopen, is_cancelled=stop.is_set)
        self.assertLess(time.monotonic() - t0, 3)

    def test_cancel_stalled_page_probe(self):
        """探测已拿到响应头，识别登录网页时收不到正文。取消应释放下载位并保留已有进度。"""
        from concurrent.futures import ThreadPoolExecutor

        for status in (200, 206):
            with self.subTest(status=status), ThreadPoolExecutor(max_workers=1) as pool:
                reached, release, stop, closed = (threading.Event() for _ in range(4))
                root = Path(tempfile.mkdtemp(dir=_TMP))
                before = {'a.part': b'partial', 'a.part.vdstate': b'progress', 'b.part': b'neighbor'}
                for name, data in before.items():
                    (root / name).write_bytes(data)

                def read(size):
                    reached.set()
                    release.wait(5)
                    return b'<html>'

                def opener(url, headers):
                    if status == 206 and headers['Range'] == 'bytes=0-0':
                        return mock.Mock(status=206, url=url, headers={'Content-Type': 'text/html',
                                                                    'Content-Range': 'bytes 0-0/5000'})
                    return mock.Mock(status=status, url=url, headers={}, read=read, close=closed.set)

                try:
                    result = pool.submit(fastdl.download, ['https://example.invalid/a'], {}, str(root / 'a.part'),
                                         opener, is_cancelled=stop.is_set, state_path=str(root / 'a.part.vdstate'))
                    self.assertTrue(reached.wait(2))
                    stop.set()
                    with self.assertRaises(fastdl.Cancelled):
                        result.result(timeout=1)
                    self.assertEqual(pool.submit(lambda: 'next').result(timeout=1), 'next')
                finally:
                    release.set()
                self.assertTrue(closed.wait(2))
                self.assertEqual({p.name: p.read_bytes() for p in root.iterdir()}, before)

    def test_static_login_page(self):
        """登录网页放在支持分段的服务器上：问大小时看不出来，不能以为文件变成了一千多字节、把下了一半的清空"""
        net = _FakeNet()
        self.addCleanup(net.srv.close)
        path, got = os.path.join(tempfile.mkdtemp(dir=_TMP), 'a.part'), []
        url, kw = net.formats('direct')[0]['url'], dict(connections=4, state_path=path + '.vdstate')

        def urlopen(url, headers):          # 按软件真的收到多少来停；按服务器发了多少的话，慢的机器上可能还没收到
            resp = _urlopen(url, headers)
            read = resp.read
            resp.read = lambda *a: got.append(len(block := read(*a))) or block
            return resp
        with self.assertRaises(fastdl.Cancelled):
            fastdl.download([url], {}, path, urlopen, is_cancelled=lambda: sum(got) > 4_000_000, **kw)
        had = fastdl.saved_progress(path, path + '.vdstate')
        self.assertGreater(had[0], 1_000_000)
        for mode in ('static', 'bare', 'page'):
            net.mode = mode
            with self.assertRaises(fastdl.DownloadFailed, msg=mode) as e:
                fastdl.download([url], {}, path, _urlopen, **kw)
            self.assertIn('网页', str(e.exception))
            self.assertEqual(fastdl.saved_progress(path, path + '.vdstate'), had)
        net.mode = ''
        fastdl.download([url], {}, path, _urlopen, **kw)
        with open(path, 'rb') as f:
            self.assertTrue(f.read() == net.data['hi'])

    def test_disk_gets_full(self):
        """下到一半存储空间用光：系统先写进去一部分、不报错，再写才报错。清理出空间接着下，中间不能缺一段"""
        body, free, lock = os.urandom(6 * 1024 * 1024), [0], threading.Lock()

        class File:
            def __init__(self, path):
                self.f = open(path, 'r+b', buffering=0)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.f.close()

            def __getattr__(self, name):
                return getattr(self.f, name)

            def write(self, data):
                with lock:
                    if not free[0]:
                        raise OSError(errno.ENOSPC, 'No space left on device')
                    n = min(len(data), free[0])
                    free[0] -= n
                return self.f.write(data[:n])
        srv = self._range_server(body)
        self.addCleanup(srv.close)
        fake = lambda p, mode='r', *a, **k: File(p) if mode == 'r+b' else open(p, mode, *a, **k)     # noqa: E731
        with mock.patch.object(fastdl, 'open', fake, create=True), mock.patch.object(fastdl, 'RETRY_STEP', 0.02):
            for room in (1_000_001, 2_345_678, 4_000_003):
                path, free[0] = os.path.join(tempfile.mkdtemp(dir=_TMP), 'a.part'), room
                kw = dict(connections=4, state_path=path + '.vdstate')
                with self.assertRaises(OSError) as e:
                    fastdl.download([f'http://127.0.0.1:{srv.port}/a'], {}, path, _urlopen, **kw)
                self.assertEqual(e.exception.errno, errno.ENOSPC)
                self.assertLessEqual(fastdl.saved_progress(path, path + '.vdstate')[0], room)      # 没写进去的不能算下好了
                free[0] = 1 << 40
                fastdl.download([f'http://127.0.0.1:{srv.port}/a'], {}, path, _urlopen, **kw)
                with open(path, 'rb') as f:
                    self.assertTrue(f.read() == body, room)

    def test_web_page_is_not_the_file(self):
        """公共 Wi-Fi 的登录网页不能存成视频、不能盖掉下了一半的；只是类型写错的照样下"""
        body = [b'<!DOCTYPE html><html>login</html>']

        def handle(h, n):
            h.send_response(200)
            h.send_header('Content-Type', 'text/html; charset=UTF-8')
            h.send_header('Content-Length', str(len(body[0])))
            h.end_headers()
            h.wfile.write(body[0])
        srv = _Server(handle)
        self.addCleanup(srv.close)
        path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'a.part')
        with open(path, 'wb') as f:
            f.write(b'x' * 1000)
        with open(path + '.vdstate', 'w') as f:
            json.dump({'total': 1000, 'segments': [[0, 1000, 600]]}, f)
        with self.assertRaises(fastdl.DownloadFailed) as e:
            fastdl.download([f'http://127.0.0.1:{srv.port}/a'], {}, path, _urlopen, state_path=path + '.vdstate')
        self.assertIn('网页', str(e.exception))
        self.assertEqual(fastdl.saved_progress(path, path + '.vdstate'), (600, 1000))
        body[0] = b'\0\0\0\x18ftypmp42' + os.urandom(5000)
        path += '2'
        fastdl.download([f'http://127.0.0.1:{srv.port}/a'], {}, path, _urlopen)
        with open(path, 'rb') as f:
            self.assertEqual(f.read(), body[0])

    def test_estimate_is_not_used_as_exact_size(self):
        body = b'x' * 17

        def handle(h, n):                 # 不支持 Range，但给了准确的 Content-Length
            h.send_response(200)
            h.send_header('Content-Length', str(len(body)))
            h.end_headers()
            h.wfile.write(body)
        srv = _Server(handle)
        try:
            path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'a.bin')
            fastdl.download([f'http://127.0.0.1:{srv.port}/a'], {}, path, _urlopen, total_hint=19)
            with open(path, 'rb') as f:
                self.assertEqual(f.read(), body)
        finally:
            srv.close()

    def test_every_connection_is_cut_early(self):
        """有的网络每条连接只让下一小截就断（连 GitHub 常见）：只要还能下到东西就接着下；一点都下不到才放弃"""
        data, give, asked = os.urandom(1024 * 1024 + 7), [40_000], []

        def handle(h, n):
            a, b = h.headers['Range'].replace('bytes=', '').split('-')
            a, b = int(a), min(int(b), len(data) - 1)
            asked.append(a)
            h.send_response(206)
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            h.wfile.write(data[a:b + 1][:give[0]])
            h.close_connection = True
        srv = _Server(handle)
        self.addCleanup(srv.close)
        url, path = f'http://127.0.0.1:{srv.port}/a', os.path.join(tempfile.mkdtemp(dir=_TMP), 'a.part')
        with mock.patch.object(fastdl, 'RETRY_STEP', 0.01):
            fastdl.download([url], {}, path, _urlopen, connections=2, state_path=path + '.vdstate')
            with open(path, 'rb') as f:
                self.assertTrue(f.read() == data)
            self.assertGreater(len(asked), 2 * 8)
            give[0] = 100                           # 每次只给几个字节：不能一直试下去
            asked.clear()
            with self.assertRaises(fastdl.Broken):
                fastdl.download([url], {}, path + '2', _urlopen, connections=2, state_path=path + '2.vdstate')
            self.assertLess(len(asked), 40)

    def closed_event(self, body):
        closed = threading.Event()
        close = body.close

        def finish():
            close()
            closed.set()
        body.close = finish
        return closed

    def test_short_sequential(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        user = folder / 'movie.mp4'
        user.write_bytes(b'keep')
        for code, size, span in [(200, 8, ''), (206, 4, 'bytes 0-3/8'), (206, 4, 'bytes 4-7/8')]:
            with self.subTest(code=code, span=span):
                path = folder / 'movie.mp4.part'
                body = io.BytesIO(b'abcd')
                closed = self.closed_event(body)
                body.status = code
                body.headers = {'Content-Length': str(size), 'Content-Range': span}
                dl = fastdl.FastDownloader(['demo'], {}, str(path), lambda *_: body)
                with self.assertRaises(fastdl.DownloadFailed):
                    dl._single()
                self.assertTrue(closed.wait(2))
                self.assertEqual(user.read_bytes(), b'keep')
        body = io.BytesIO(b'abcdefgh')
        body.status = 206
        body.headers = {'Content-Range': 'bytes 0-7/8'}
        fastdl.FastDownloader(['demo'], {}, str(path), lambda *_: body)._single()
        self.assertEqual(path.read_bytes(), b'abcdefgh')

    def test_compare_rejects_longer_range(self):
        body = io.BytesIO(b'abcde')
        closed = self.closed_event(body)
        body.status = 206
        body.headers = {'Content-Range': 'bytes 0-4/8'}
        dl = fastdl.FastDownloader(['demo'], {}, '', lambda *_: body)
        dl.total = 8
        self.assertFalse(dl._compare(io.BytesIO(b'abcdefgh'), 0, 4))
        self.assertTrue(closed.wait(2))

    def test_tag_switch_at_second_chunk(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        user, path = folder / 'file', folder / 'file.part'
        user.write_bytes(b'user')
        seen = []

        def open_part(url, headers):
            a, b = map(int, headers['Range'][6:].split('-'))
            seen.append(a)
            body = io.BytesIO((b'A' if a == 0 else b'B') * (b - a + 1))
            body.status = 206
            body.headers = {'Content-Type': 'video/mp4', 'Content-Range': f'bytes {a}-{b}/8',
                            'ETag': '"first"' if a == 0 else '"second"'}
            return body
        dl = fastdl.FastDownloader(['demo'], {}, str(path), open_part, connections=1, max_request=4)
        with mock.patch.object(fastdl, 'RETRY_STEP', .001), self.assertRaisesRegex(fastdl.DownloadFailed, '刚才的不一样'):
            dl.run()
        self.assertEqual(seen[:3], [0, 0, 4])
        self.assertEqual(path.read_bytes(), b'AAAA' + bytes(4))
        self.assertEqual(user.read_bytes(), b'user')

    def test_out_of_order_with_clock_jumps(self):
        from itertools import cycle
        size = 256 * 1024
        data = b'a' * size + b'b' * size
        later = threading.Event()
        replies = []

        def serve(h, _):
            a, b = map(int, h.headers['Range'][6:].split('-'))
            if not a and b:
                later.wait(3)
            h.send_response(206)
            h.send_header('Content-Type', 'video/mp4')
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            if b:
                replies.append((a, clock.time()))
            h.wfile.write(data[a:b + 1])
            if a:
                later.set()

        srv = _Server(serve)
        self.addCleanup(srv.close)
        path = Path(tempfile.mkdtemp(dir=_TMP)) / 'video.mp4'
        with mock.patch.object(fastdl, 'time', wraps=time) as clock:
            clock.time.side_effect = cycle((10_000, 1))
            for _ in range(3):
                later.clear()
                replies.clear()
                dl = fastdl.FastDownloader([f'http://127.0.0.1:{srv.port}/a'], {}, str(path), _urlopen,
                                            connections=2, min_split=size)
                dl.run()
                self.assertEqual(replies, [(size, 10_000), (0, 1)])
                self.assertEqual(path.read_bytes(), data)
                self.assertEqual(dl.fetched, len(data))

    def test_wrong_range_is_rejected(self):
        data = os.urandom(3 * 1024 * 1024 + 123)
        bad = set()

        def handle(h, n):
            rng = h.headers.get('Range', '')
            a, b = rng.replace('bytes=', '').split('-')
            a, b = int(a), min(int(b), len(data) - 1)
            if a > 0 and a not in bad:    # 每段第一次请求：故意返回错位但等长的内容
                bad.add(a)
                a2, b2 = a - 1, b - 1
            else:
                a2, b2 = a, b
            h.send_response(206)
            h.send_header('Content-Range', f'bytes {a2}-{b2}/{len(data)}')
            h.send_header('Content-Length', str(b2 - a2 + 1))
            h.end_headers()
            h.wfile.write(data[a2:b2 + 1])
        srv = _Server(handle)
        try:
            path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'b.bin')
            fastdl.download([f'http://127.0.0.1:{srv.port}/b'], {}, path, _urlopen, connections=3,
                            chunk_size=1024 * 1024)
            with open(path, 'rb') as f:
                self.assertEqual(hashlib.sha256(f.read()).hexdigest(), hashlib.sha256(data).hexdigest())
            self.assertTrue(bad)
        finally:
            srv.close()


    @staticmethod
    def _range_server(data, delay=lambda start: 0.0, sent=None, strong=False):
        """支持 Range 的服务器：每 64KB 停 delay(这一段的起点) 秒（模拟慢线路），sent 记下一共发了多少字节"""
        def handle(h, n):
            rng = h.headers.get('Range', '') or f'bytes=0-{len(data) - 1}'
            a, b = rng.replace('bytes=', '').split('-')
            a, b = int(a), min(int(b), len(data) - 1)
            h.send_response(206)
            if strong:
                h.send_header('ETag', '"same"')
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            pause = delay(a)
            for i in range(a, b + 1, 64 * 1024):
                chunk = data[i:min(i + 64 * 1024, b + 1)]
                h.wfile.write(chunk)
                if sent is not None:
                    sent.append(len(chunk))
                if pause:
                    time.sleep(pause)
        return _Server(handle)

    def test_resume_on_another_mirror_with_same_md5_tag(self):
        """同一个文件放在几家云上（B站）：各家的 ETag 都是内容的 MD5，只是大小写不同。
        暂停、重开后测速选中另一家节点，要接着下，不能当成内容变了。MD5 不同或不是 MD5 的标记，照旧不续用。"""
        data = os.urandom(6 * 1024 * 1024 + 77)
        tags = {'/ali': '"27A310F5E2D15CBFD9A15B592BC7CC9F"', '/cos': '"27a310f5e2d15cbfd9a15b592bc7cc9f"',
                '/other': '"37a310f5e2d15cbfd9a15b592bc7cc9f"', '/multi': '"27a310f5e2d15cbfd9a15b592bc7cc9f-1"'}
        sent = []

        def handle(h, n):
            a, b = h.headers['Range'].replace('bytes=', '').split('-')
            a, b = int(a), min(int(b), len(data) - 1)
            h.send_response(206)
            h.send_header('ETag', tags[h.path])
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            for i in range(a, b + 1, 64 * 1024):
                chunk = data[i:min(i + 64 * 1024, b + 1)]
                h.wfile.write(chunk)
                sent.append(len(chunk))
                time.sleep(0.03)
        srv = _Server(handle)
        self.addCleanup(srv.close)
        self.assertTrue(fastdl._same_tag(tags['/ali'], tags['/cos']))
        for other in ('/other', '/multi'):
            self.assertFalse(fastdl._same_tag(tags['/cos'], tags[other]), other)
        self.assertFalse(fastdl._same_tag('"Abc"', '"abc"'))       # 不是 MD5 的标记要一字不差
        for second, resumes in (('/cos', True), ('/other', False), ('/multi', False)):
            with self.subTest(second=second):
                path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'v.mp4.part')
                state = path + '.vdstate'
                stop = threading.Event()
                kw = dict(connections=4, state_path=state, bind_part=True, resource=('video', 'fmt'))
                with self.assertRaises(fastdl.Cancelled):
                    fastdl.download([f'http://127.0.0.1:{srv.port}/ali'], {}, path, _urlopen, is_cancelled=stop.is_set,
                                    on_progress=lambda done, *_: stop.set() if done > len(data) // 3 else None, **kw)
                first = sum(sent)
                before = open(path, 'rb').read()
                sent.clear()
                run = lambda: fastdl.download([f'http://127.0.0.1:{srv.port}{second}'], {}, path, _urlopen, restored=True, **kw)  # noqa: E731
                if resumes:
                    run()
                    with open(path, 'rb') as f:
                        self.assertEqual(hashlib.sha256(f.read()).hexdigest(), hashlib.sha256(data).hexdigest())
                    self.assertLess(sum(sent), len(data) - first // 2)       # 只补没下完的，没有整份重读
                else:
                    with self.assertRaises(fastdl.ChangedPart):
                        run()
                    self.assertEqual(open(path, 'rb').read(), before)
                    self.assertTrue(os.path.exists(state))
                sent.clear()

    def test_resume_only_fetches_the_rest(self):
        """暂停（取消）后再下：按进度文件只补没下完的部分，结果和原文件一样"""
        data = os.urandom(6 * 1024 * 1024 + 77)
        sent = []
        srv = self._range_server(data, delay=lambda a: 0.03, sent=sent)
        try:
            path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'r.bin')
            state = path + '.state'
            stop = threading.Event()

            def prog(done, total, speed):
                if done > len(data) // 3:
                    stop.set()
            url = f'http://127.0.0.1:{srv.port}/r'
            with self.assertRaises(fastdl.Cancelled):
                fastdl.download([url], {}, path, _urlopen, connections=4, state_path=state, on_progress=prog,
                                is_cancelled=stop.is_set)
            self.assertTrue(os.path.exists(state))
            first = sum(sent)
            sent.clear()
            fastdl.download([url], {}, path, _urlopen, connections=4, state_path=state)
            with open(path, 'rb') as f:
                self.assertEqual(hashlib.sha256(f.read()).hexdigest(), hashlib.sha256(data).hexdigest())
            self.assertFalse(os.path.exists(state))
            # 第二次只下了剩下的（加上第一次断开时没写进去的零头），远少于整个文件
            self.assertLess(sum(sent), len(data) - first // 2)
        finally:
            srv.close()

    def test_idle_connections_take_over_slow_part(self):
        """一段特别慢：别的连接下完自己的就把它劈开接走，整体不被它拖住，内容也不错"""
        data = os.urandom(8 * 1024 * 1024)
        slow_from = 6 * 1024 * 1024           # 最后一段（4 条连接时从 6MB 开始）每 64KB 停 0.2 秒
        srv = self._range_server(data, delay=lambda a: 0.2 if a == slow_from else 0.0)
        try:
            path = os.path.join(tempfile.mkdtemp(dir=_TMP), 's.bin')
            t0 = time.monotonic()
            d = fastdl.FastDownloader([f'http://127.0.0.1:{srv.port}/s'], {}, path, _urlopen, connections=4)
            d.run()
            took = time.monotonic() - t0
            with open(path, 'rb') as f:
                self.assertEqual(hashlib.sha256(f.read()).hexdigest(), hashlib.sha256(data).hexdigest())
            self.assertGreater(d.steals, 0)
            self.assertLess(took, 6.0)      # 慢的那段单独下要 32 × 0.2 = 6.4 秒
        finally:
            srv.close()

    @staticmethod
    def _stall_server(data, give, hold):
        """每条连接给 give 字节就卡死：不给数据，也不断开，直到 hold 被设上"""
        def handle(h, n):
            a, b = h.headers['Range'].replace('bytes=', '').split('-')
            a, b = int(a), min(int(b), len(data) - 1)
            h.send_response(206)
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            h.wfile.write(data[a:min(b + 1, a + give)])
            h.wfile.flush()
            if b + 1 > a + give:
                hold.wait(60)
        return _Server(handle)

    def test_dead_connections_are_replaced(self):
        """连接卡死（连着，没有数据）：几秒就另开一条接着下，不等 20 秒超时；内容不错"""
        data, hold = os.urandom(5 * 1024 * 1024 + 99), threading.Event()
        srv = self._stall_server(data, 900 * 1024, hold)
        old = fastdl.STALL, fastdl.STALL_FIRST
        fastdl.STALL, fastdl.STALL_FIRST = 0.6, 1.2
        try:
            path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'd.bin')
            t0 = time.monotonic()
            d = fastdl.FastDownloader([f'http://127.0.0.1:{srv.port}/d'], {}, path, _urlopen, connections=4, state_path=path + '.state')
            d.run()
            took = time.monotonic() - t0
            os.replace(path, path + '.done')         # 卡死的连接不能还占着文件，不然下完了改不了名
            with open(path + '.done', 'rb') as f:
                self.assertEqual(hashlib.sha256(f.read()).hexdigest(), hashlib.sha256(data).hexdigest())
            self.assertGreater(d.stalls, 0)
            self.assertLess(took, 8)
        finally:
            fastdl.STALL, fastdl.STALL_FIRST = old
            hold.set()
            srv.close()

    def test_says_reconnecting_only_when_nothing_moves(self):
        """所有连接都没有数据时才说「正在重新连接」；只有一条卡死、别的还在下，悄悄换掉就行"""
        for ago, want in ((0.1, []), (10.0, ['说了'])):
            told, started = [], []
            d = fastdl.FastDownloader(['http://127.0.0.1:1/x'], {}, os.path.join(_TMP, 'w.bin'), _urlopen, connections=2,
                                      on_stall=lambda: told.append('说了'))
            now = time.monotonic()
            s = fastdl._Seg(0, 1 << 20)
            s.by = fastdl._Conn(0)
            s.by.file = mock.Mock()
            s.busy, s.fetch_start, s.last_recv, s.recv = True, now - 20, now - 10, 50 << 20
            d._segs, d._live, d._last_data = [s], 1, now - ago
            d._start = lambda url_i, seg=None: (started.append(seg), d._gone())     # 不真的去连
            d._watch()
            self.assertEqual((told, len(started), d.stalls), (want, 1, 1))

    def test_pause_does_not_wait_for_dead_connections(self):
        """连接卡死时点暂停：马上停，不等超时；再继续时只补没下完的"""
        data, hold, stop = os.urandom(4 * 1024 * 1024), threading.Event(), threading.Event()
        srv = self._stall_server(data, 256 * 1024, hold)
        try:
            path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'p.bin')
            threading.Timer(1.0, stop.set).start()
            t0 = time.monotonic()
            with self.assertRaises(fastdl.Cancelled):
                fastdl.download([f'http://127.0.0.1:{srv.port}/p'], {}, path, _urlopen, connections=4, state_path=path + '.state',
                                is_cancelled=stop.is_set)
            self.assertLess(time.monotonic() - t0, 4)
            with open(path + '.state', encoding='utf-8') as f:
                segs = json.load(f)['segments']
            left = len(data) - sum(b - a - d for a, b, d in segs)         # 卡死之前收到的（最后不满一块的不算）
            self.assertTrue(4 * 200 * 1024 < left <= 4 * 256 * 1024, left)
        finally:
            hold.set()
            srv.close()

    def test_slow_but_alive_is_left_alone(self):
        """只是慢（一块数据要收好几秒）不算卡死：不能反复重连、把收到一半的数据扔掉"""
        s = fastdl._Seg(0, 1 << 20)
        s.busy, s.fetch_start, s.last_recv, s.want = True, 100.0, 100.0, 16384
        self.assertFalse(s.stuck(107.9))                # 刚连上：多等一会儿
        self.assertTrue(s.stuck(108.1))
        s.recv, s.last_recv = 16384, 105.0              # 5 秒收了一块（3 KB/s）：下一块等 20 秒
        self.assertFalse(s.stuck(124.9))
        self.assertTrue(s.stuck(125.1))
        s.recv, s.last_recv = 50 << 20, 105.0           # 本来很快：4 秒没有数据就是卡死了
        self.assertFalse(s.stuck(108.9))
        self.assertTrue(s.stuck(109.1))
        s.writing = 1                                   # 在写硬盘，不是等网络
        self.assertFalse(s.stuck(200))

    def test_no_sparse_file_goes_front_to_back(self):
        """U 盘、移动硬盘（exFAT）不能用稀疏文件：往后面写之前系统要把中间全填上零，所以从前往后一小段一小段地下"""
        data, starts = os.urandom(3 * 1024 * 1024), []
        srv = self._range_server(data, delay=lambda a: starts.append(a) or 0.0)
        old = fastdl._set_sparse, fastdl.FRONT_CHUNK
        fastdl._set_sparse, fastdl.FRONT_CHUNK = lambda f: False, 256 * 1024
        try:
            path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'x.bin')
            fastdl.download([f'http://127.0.0.1:{srv.port}/x'], {}, path, _urlopen, connections=3)
            with open(path, 'rb') as f:
                self.assertEqual(hashlib.sha256(f.read()).hexdigest(), hashlib.sha256(data).hexdigest())
            self.assertEqual(sorted(set(starts)), [i * 256 * 1024 for i in range(12)])
            self.assertLess(max(starts[:4]), 5 * 256 * 1024)        # 第 0 个是问文件大小；先下的都在前面
        finally:
            fastdl._set_sparse, fastdl.FRONT_CHUNK = old
            srv.close()

    def test_rank_does_not_wait_for_dead_node(self):
        """有一个节点连不上：别的测完就开始，不陪它等；画面测过的节点，声音不用再测"""
        asked = []

        class R:
            def __init__(self):
                self.left = 2

            def read(self, n):
                self.left -= 1
                return b'x' * n if self.left >= 0 else b''

            def close(self):
                pass

        def opener(url, headers):
            asked.append(url)
            time.sleep(6 if 'dead' in url else 0.2 if 'slow' in url else 0.02)
            return R()
        known = {}
        t0 = time.monotonic()
        got = fastdl.rank_urls(['http://dead/v', 'http://slow/v', 'http://fast/v'], {}, opener, probe_bytes=128 * 1024, known=known)
        self.assertLess(time.monotonic() - t0, 2)
        self.assertEqual(got, ['http://fast/v', 'http://slow/v', 'http://dead/v'])
        asked.clear()
        self.assertEqual(fastdl.rank_urls(['http://dead/a', 'http://slow/a', 'http://fast/a'], {}, opener, known=known),
                         ['http://fast/a', 'http://slow/a', 'http://dead/a'])
        self.assertEqual(asked, [])

    def test_frozen_piece_retries_sooner(self):
        """分片下载：同一片第一次最多等 10 秒，再卡住才多等；解析时照旧"""
        seen = []

        class Y:
            params = {'vd_frag': fragfix.FragState()}

            def urlopen(self, req):
                seen.append(req.extensions.get('timeout'))
        from yt_dlp.networking import Request
        y = Y()
        core._patch_urlopen(y)
        for u in ('http://a/1.ts', 'http://a/2.ts', 'http://a/1.ts', 'http://a/1.ts', 'http://a/1.ts'):
            y.urlopen(Request(u))
        y.urlopen(Request('http://a/1.ts', extensions={'timeout': 3}))
        self.assertEqual(seen, [10, 10, 20, 30, 30, 3])
        seen.clear()
        y = Y()
        y.params = {}
        core._patch_urlopen(y)
        y.urlopen('http://a/page')
        self.assertEqual(seen, [None])

    def test_old_default_of_parallel_pieces(self):
        """分片线程以前默认 4，现在默认 8：没改过的跟着变一次，之后用户自己改成 4 的不再动"""
        from app import config
        path = config.CONFIG_PATH
        config.CONFIG_PATH = os.path.join(tempfile.mkdtemp(dir=_TMP), 'settings.json')
        try:
            self.assertEqual(config.Settings.load().fragment_threads, 8)
            for old, want in ((4, 8), (2, 2), (16, 16)):
                with open(config.CONFIG_PATH, 'w', encoding='utf-8') as f:
                    json.dump({'fragment_threads': old, 'theme': 'dark'}, f)
                s = config.Settings.load()
                self.assertEqual(s.fragment_threads, want)
            s.fragment_threads = 4
            s.save()
            self.assertEqual(config.Settings.load().fragment_threads, 4)
        finally:
            config.CONFIG_PATH = path


@needs('yt_dlp')
class FastFDTest(unittest.TestCase):
    """yt-dlp 下载直链格式时换成多连接（app/fastfd.py）"""

    class _S:
        proxy, cookie_mode, cookie_browser, cookie_file = '', 'none', '', ''

    def _run(self, url, out, conns=4, should_stop=None, hook=None):
        opts = core.base_options(self._S(), core._Logger())
        opts.update(outtmpl={'default': os.path.join(out, '%(id)s.%(ext)s')}, noprogress=True,
                    vd_connections=conns, vd_should_stop=should_stop or (lambda: False),
                    progress_hooks=[hook] if hook else [])
        with core.new_ydl(opts) as ydl:
            ydl.process_ie_result({'id': 'v', 'title': 'v', 'ext': 'mp4', 'format_id': 'f1', 'extractor': 'test',
                                   'extractor_key': 'Test', 'webpage_url': 'http://x', 'url': url}, download=True)
        return os.path.join(out, 'v.mp4')

    @staticmethod
    def _sha(path):
        with open(path, 'rb') as f:
            return hashlib.sha256(f.read()).hexdigest()

    def test_retry_only_resets_on_saved_progress(self):
        """反复从头收到相同前缀要限次。每次续传都能多下一段时可继续重连。"""
        from app import fastfd
        data = b'aaaabbbbcccc'
        for mode in ('single', 'changed', 'resume'):
            with self.subTest(mode=mode):
                root = Path(tempfile.mkdtemp(dir=_TMP))
                target = root / 'a.mp4'
                neighbor = root / 'b.mp4.part'
                neighbor.write_bytes(b'keep')
                attempts, received = [], []

                def serve(req):
                    span = req.headers.get('Range')
                    if span == 'bytes=0-0':
                        attempts.append(span)
                    if mode == 'single':
                        response = io.BytesIO(data[:4])
                        response.status = 200
                        response.headers = {'Content-Type': 'video/mp4', 'Content-Length': str(len(data))}
                        return response
                    start = int(span[6:].split('-')[0])
                    probe = span == 'bytes=0-0'
                    limit = 4 * len(attempts) if mode == 'resume' else 4
                    if start >= limit:
                        raise ConnectionError('断流')
                    end = 1 if probe else limit
                    if not probe:
                        received.append(start)
                    response = io.BytesIO(data[start:end])
                    response.status = 206
                    response.headers = {'Content-Type': 'video/mp4', 'Content-Range': f'bytes {start}-{end-1}/{len(data)}',
                                        'ETag': f'"{len(attempts)}"' if mode == 'changed' else '"same"'}
                    return response

                opts = core.base_options(self._S(), core._Logger())
                opts.update(vd_connections=2, retries=1, retry_sleep_functions={'http': lambda n: 0},
                            vd_should_stop=lambda: len(attempts) > 3)  # 旧版无限重试时也能结束测试
                with core.new_ydl(opts) as ydl, mock.patch.object(fastdl, 'RETRY_STEP', 0):
                    ydl.urlopen = serve
                    fd = fastfd.fd_class()(ydl, opts)
                    info = {'url': 'https://example.invalid/a', 'id': 'a', 'format_id': 'v'}
                    if mode == 'resume':
                        self.assertTrue(fd.real_download(str(target), info))
                        self.assertEqual(received, [0, 4, 8])
                        self.assertEqual(target.read_bytes(), data)
                    else:
                        with self.assertRaises((fastdl.DownloadFailed, ConnectionError)):
                            fd.real_download(str(target), info)
                        self.assertEqual(len(attempts), 2)
                        self.assertFalse(target.exists())
                        self.assertEqual(len(list(root.glob('a.mp4.part.old-*'))), 1)
                        self.assertEqual((root / 'a.mp4.part').read_bytes()[:4], data[:4])
                self.assertEqual(neighbor.read_bytes(), b'keep')

    def test_direct_format_uses_several_connections(self):
        data = os.urandom(5 * 1024 * 1024 + 5)
        srv = FastDownloadTest._range_server(data)
        try:
            out = tempfile.mkdtemp(dir=_TMP)
            path = self._run(f'http://127.0.0.1:{srv.port}/v', out)
            self.assertEqual(self._sha(path), hashlib.sha256(data).hexdigest())
            self.assertGreater(srv.count, 3)        # 探测 1 次 + 至少 3 条连接
            self.assertEqual(sorted(os.listdir(out)), ['v.mp4'])     # 不留 .part / .vdstate
        finally:
            srv.close()

    def test_pause_then_resume_only_fetches_the_rest(self):
        data = os.urandom(6 * 1024 * 1024 + 3)
        sent = []
        srv = FastDownloadTest._range_server(data, delay=lambda a: 0.03, sent=sent, strong=True)
        try:
            out = tempfile.mkdtemp(dir=_TMP)
            url = f'http://127.0.0.1:{srv.port}/v'
            stop = threading.Event()

            def hook(d):
                if d.get('status') == 'downloading' and (d.get('downloaded_bytes') or 0) > len(data) // 3:
                    stop.set()
            from yt_dlp.utils import DownloadCancelled
            with self.assertRaises(DownloadCancelled):
                self._run(url, out, should_stop=stop.is_set, hook=hook)
            self.assertTrue(os.path.exists(os.path.join(out, 'v.mp4.part.vdstate')))
            first = sum(sent)
            sent.clear()
            # 设置改成 1 条连接也要接着多连接的进度下（不能当成下完了）
            path = self._run(url, out, conns=1)
            self.assertEqual(self._sha(path), hashlib.sha256(data).hexdigest())
            self.assertLess(sum(sent), len(data) - first // 2)
            self.assertEqual(sorted(os.listdir(out)), ['v.mp4'])
        finally:
            srv.close()

    def test_file_is_busy_when_renaming(self):
        """下完改名时文件被别的程序占着（杀毒软件）：再来一次直接改名，不从头下"""
        data, sent, real = os.urandom(5 * 1024 * 1024 + 5), [], os.replace
        srv = FastDownloadTest._range_server(data, sent=sent, strong=True)
        self.addCleanup(srv.close)
        out, url = tempfile.mkdtemp(dir=_TMP), f'http://127.0.0.1:{srv.port}/v'

        def replace(src, dst, **kw):
            if str(src).endswith('.part'):
                raise PermissionError(13, 'being used by another process', src)
            return real(src, dst, **kw)
        with mock.patch.object(os, 'replace', replace), mock.patch.object(core, '_FILE_RETRY_WAIT', (0,) * 5):
            with self.assertRaisesRegex(Exception, 'being used by another process'):
                self._run(url, out)
        sent.clear()
        self.assertEqual(self._sha(self._run(url, out)), hashlib.sha256(data).hexdigest())
        self.assertLess(sum(sent), 1000)
        self.assertEqual(sorted(os.listdir(out)), ['v.mp4'])

    def test_single_connection_part_is_continued(self):
        """yt-dlp 自己的下载器下了一半的 .part（前面的字节是好的）：多连接接着下剩下的"""
        data = os.urandom(4 * 1024 * 1024 + 9)
        sent = []
        srv = FastDownloadTest._range_server(data, sent=sent)
        try:
            out = tempfile.mkdtemp(dir=_TMP)
            have = 3 * 1024 * 1024
            with open(os.path.join(out, 'v.mp4.part'), 'wb') as f:
                f.write(data[:have])
            path = self._run(f'http://127.0.0.1:{srv.port}/v', out)
            self.assertEqual(self._sha(path), hashlib.sha256(data).hexdigest())
            # 没有可靠标记，要把前面已有的字节全部重读比对，再接着下。
            self.assertGreaterEqual(sum(sent), len(data))
        finally:
            srv.close()

    def test_server_ignoring_range_falls_back_to_one_connection(self):
        data = os.urandom(3 * 1024 * 1024)

        def handle(h, n):         # 探测时假装支持分段，真下载时不管 Range、总是给整个文件
            if h.headers.get('Range') == 'bytes=0-0':
                h.send_response(206)
                h.send_header('Content-Range', f'bytes 0-0/{len(data)}')
                h.send_header('Content-Length', '1')
                h.end_headers()
                h.wfile.write(data[:1])
                return
            h.send_response(200)
            h.send_header('Content-Length', str(len(data)))
            h.end_headers()
            h.wfile.write(data)
        srv = _Server(handle)
        try:
            out = tempfile.mkdtemp(dir=_TMP)
            t0 = time.monotonic()
            path = self._run(f'http://127.0.0.1:{srv.port}/v', out)
            self.assertEqual(self._sha(path), hashlib.sha256(data).hexdigest())
            self.assertLess(time.monotonic() - t0, 5)
            self.assertEqual(sorted(os.listdir(out)), ['v.mp4'])
        finally:
            srv.close()

    def test_expired_url_is_reported_for_reparse_and_keeps_progress(self):
        """地址过期（403）：不在这里反复重试，马上报「HTTP Error 403」给 core 重新解析；进度文件留着，换了地址接着下"""
        data = os.urandom(4 * 1024 * 1024)
        served = [0]

        def handle(h, n):
            rng = h.headers.get('Range', '')
            a, b = rng.replace('bytes=', '').split('-')
            a, b = int(a), min(int(b), len(data) - 1)
            if a > 0 and served[0] > 1024 * 1024:
                h.send_response(403)
                h.send_header('Content-Length', '0')
                h.end_headers()
                return
            h.send_response(206)
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            for i in range(a, min(b + 1, a + 256 * 1024), 64 * 1024):     # 每次最多给 256KB 就断开（逼它重新请求）
                h.wfile.write(data[i:min(i + 64 * 1024, b + 1)])
                served[0] += 64 * 1024
                time.sleep(0.02)
        srv = _Server(handle)
        try:
            out = tempfile.mkdtemp(dir=_TMP)
            from yt_dlp.utils import DownloadError
            t0 = time.monotonic()
            with self.assertRaises(DownloadError) as cm:
                self._run(f'http://127.0.0.1:{srv.port}/v', out)
            self.assertIn('HTTP Error 403', str(cm.exception))
            self.assertLess(time.monotonic() - t0, 15)
            self.assertTrue(os.path.exists(os.path.join(out, 'v.mp4.part.vdstate')))
        finally:
            srv.close()

    def test_subtitles_and_hls_are_not_taken_over(self):
        from app import fastfd
        p = {'vd_connections': 8}
        self.assertTrue(fastfd.eligible({'url': 'https://a/b.mp4', 'format_id': '1', 'protocol': 'https'}, p))
        self.assertFalse(fastfd.eligible({'url': 'https://a/b.srt', 'protocol': 'https'}, p))
        self.assertFalse(fastfd.eligible({'url': 'https://a/b.m3u8', 'format_id': '1', 'protocol': 'm3u8_native'}, p))
        self.assertFalse(fastfd.eligible({'url': 'https://a/b.mp4', 'format_id': '1', 'protocol': 'https'}, {}))
        self.assertFalse(fastfd.eligible({'url': 'https://a/b.mp4', 'format_id': '1', 'protocol': 'https',
                                          'fragments': [{}]}, p))
