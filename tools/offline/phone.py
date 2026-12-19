"""手机版断网、恢复和取消。"""
import itertools
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
from testkit import needs, BRIDGE
from app import core
from .support import _Server, _small_buffer, slow_suite
from . import _TMP


@needs('yt_dlp')
class PhoneCoreInfoTest(unittest.TestCase):
    """第一次导入必须在独立进程。使用本机依赖的副本或自制坏包，测试目录与登录资料隔离。"""
    def setUp(self):
        import importlib.util
        from pathlib import Path
        from app import core_update as cu
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory(dir=_TMP)))
        self.root = self.data / 'VideoDownloader'
        self.root.mkdir()
        (self.root / 'config.json').write_bytes(b'{}')
        self.neighbor = self.root / 'core_update.mine'
        self.neighbor.write_bytes(b'keep')
        self.source = Path(importlib.util.find_spec('yt_dlp').origin).parent
        self.bundled = cu._read_version(self.source / 'version.py')
        self.assertTrue(self.bundled)

    def stage(self, good=False, corrupt=True):
        from app import core_update as cu
        pkg = self.root / 'core_update.next' / 'yt_dlp'
        if good:
            shutil.copytree(self.source, pkg, ignore=shutil.ignore_patterns('__pycache__'))
        else:
            pkg.mkdir(parents=True)
            (pkg / '__init__.py').write_bytes(b'raise RuntimeError("bad")')
        version = pkg / 'version.py'
        content = version.read_text(encoding='utf8').replace(self.bundled, '2099.01.01') if good else "__version__ = '2099.01.01'\n"
        version.write_text(content, encoding='utf8')
        cu._write_manifest(str(pkg.parent))
        if not good and corrupt:
            (pkg / '__init__.py').write_bytes(
                b'from pathlib import Path\n(Path(__file__).parents[2] / "executed").touch()\n'
                b'raise RuntimeError("corrupt fixture")')

    def launch(self, mode=''):
        import subprocess
        from testkit import ROOT
        code = """
import json, os, sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import android_bridge as bridge
from app import core_update as cu
cu.bundled_version = lambda: sys.argv[2]
mode = sys.argv[3]
if mode == 'locked':
    patch.object(cu, '_retire', side_effect=PermissionError('locked')).start()
bridge.init(os.environ['APPDATA'], os.environ['APPDATA'])
if mode != 'info-first':
    # PyBridge.init 设置这三项之后才允许页面查版本、后台预加载。
    bridge.set_media_caps(object())
    bridge.set_js_engine(object())
    bridge.set_page_fetcher(object())
    import bridge_js
    assert bridge_js._V8_REGISTERED
before = json.loads(bridge.core_info())
bridge._core.yt()
after = json.loads(bridge.core_info())
if mode == 'reset':
    bridge.core_reset()
print(json.dumps([before, after, json.loads(bridge.core_info()), cu.override_active(), cu.current_version()]))
"""
        result = subprocess.run([sys.executable, '-B', '-c', code, BRIDGE, self.bundled, mode],
                                cwd=ROOT, timeout=60, env=dict(os.environ, APPDATA=str(self.data)), capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr[-900:])
        self.assertFalse((self.root / 'executed').exists(), '自检前已执行损坏的更新包')
        self.assertEqual(self.neighbor.read_bytes(), b'keep')
        before, after, last, active, version = json.loads(result.stdout)
        self.assertEqual((after['version'], after['active']), (version, active))
        self.assertEqual(before, after)  # 启动时设置页刷新与后台预加载可能先后到达
        return after, last

    def test_bad_update_then_restart(self):
        self.stage()
        failed, _ = self.launch()
        self.assertEqual((failed['active'], failed['version'], failed['downloaded']), (False, self.bundled, ''))
        self.assertIn('内置', failed['error'])
        fresh, _ = self.launch()
        self.assertEqual((fresh['active'], fresh['version'], fresh['downloaded'], fresh['error']),
                         (False, self.bundled, '', ''))

    def test_failed_update_left_on_disk_is_not_pending(self):
        self.stage()
        failed, _ = self.launch('locked')
        self.assertTrue((self.root / 'core_update' / 'versions.json').is_file())
        self.assertEqual((failed['active'], failed['version'], failed['downloaded']), (False, self.bundled, ''))
        self.assertIn('内置', failed['error'])

    def test_info_before_js_registration(self):
        self.stage()
        failed, _ = self.launch('info-first')
        self.assertFalse(failed['active'])
        self.assertIn('内置', failed['error'])

    def test_js_registration_after_failed_smoke_test(self):
        self.stage(corrupt=False)
        failed, _ = self.launch()
        self.assertEqual((failed['active'], failed['version']), (False, self.bundled))
        self.assertIn('内置', failed['error'])

    def test_good_update_and_deliberate_reset(self):
        self.stage(good=True)
        active, reset = self.launch('reset')
        self.assertEqual((active['active'], active['version'], active['downloaded'], active['error']),
                         (True, '2099.01.01', '2099.01.01', ''))
        self.assertEqual((reset['active'], reset['downloaded'], reset['error']), (True, '', ''))
        fresh, _ = self.launch()
        self.assertEqual((fresh['active'], fresh['version'], fresh['downloaded'], fresh['error']),
                         (False, self.bundled, '', ''))


@needs('yt_dlp')
class PhoneFinishTest(unittest.TestCase):
    """卡在普通流末尾或附件网络读取。只让假响应等待，文件仍由原下载线程处理。"""
    def setUp(self):
        sys.path.insert(0, BRIDGE)
        self.addCleanup(sys.path.remove, BRIDGE)
        import android_bridge as b
        import bridge_extras as extras
        self.b, self.extras = b, extras
        self.tmp = self.enterContext(tempfile.TemporaryDirectory(dir=_TMP))
        self.stop = threading.Event()
        self.cb = mock.Mock()
        self.cb.is_cancelled.side_effect = self.stop.is_set
        self.info = dict(id='demo', title='test', formats=[dict(format_id='v', protocol='m3u8_native')])
        self.opt = core.QualityOption('test', 'test', 'v', 'video', streams=[('v', 100)])
        self.ydl = core.yt().YoutubeDL
        self.enterContext(mock.patch.object(b, '_core', core))
        self.enterContext(mock.patch.object(core, 'folder_cookies', return_value=[]))
        self.enterContext(mock.patch.object(core, 'base_options', return_value={'quiet': True}))
        self.enterContext(mock.patch.object(core, 'pick_subtitles', return_value=(['zh'], [])))
        self.enterContext(mock.patch.object(core, 'fix_hls_subs', return_value=self.info))
        self.enterContext(mock.patch.object(extras.results, 'video', return_value=(self.info, [])))
        self.enterContext(mock.patch.object(b, '_cover_url', return_value='https://offline.invalid/cover'))

    def stalled(self, work, cancel=True):
        entered, release, closed, left = (threading.Event() for _ in range(4))
        result = []

        def read(*args):
            entered.set()
            release.wait(5)
            return b'late'
        response = types.SimpleNamespace(read=read, close=closed.set, headers={})
        def process(ydl, info, download):
            if not ydl.params.get('skip_download'):
                ydl.params['progress_hooks'][0](dict(status='downloading', info_dict={'format_id': 'v'},
                                                     total_bytes=100, downloaded_bytes=99))
            ydl.urlopen('https://offline.invalid/body').read()
            return {}
        def run():
            try:
                result.append(work())
            except Exception as e:
                result.append(e)
            finally:
                left.set()

        def urlopen(self, req):
            return response
        with mock.patch.object(self.ydl, 'urlopen', urlopen), mock.patch.object(self.ydl, 'process_ie_result', process):
            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            try:
                self.assertTrue(entered.wait(2), result)
                if cancel:
                    self.stop.set()
                self.assertTrue(left.wait(1), '队列仍在等卡住的响应')
            finally:
                release.set()
                thread.join(2)
            self.assertTrue(closed.wait(2))
        return result[0]

    def test_cancel_stalled_network_check(self):
        import bridge_download
        self.info['formats'][0]['url'] = 'https://offline.invalid/video'
        self.assertFalse(self.stalled(lambda: bridge_download._answers(self.info, self.opt, self.cb)))

    def test_cancel_stalled_last_read(self):
        result = self.stalled(lambda: self.b._download_option(self.info, self.opt, self.tmp, self.cb))
        self.assertIsInstance(result, self.b._Cancelled)
        self.assertEqual(self.cb.on_progress.call_args.args[:2], (99, 100))

    def test_cancel_subtitle(self):
        self.assertEqual(self.stalled(lambda: self.extras._download_subs(self.info, self.opt, self.tmp, self.cb)), [])

    def test_cancel_cover_and_danmaku(self):
        result = self.stalled(lambda: self.extras.cover('test', self.tmp, self.cb))
        self.assertIn('error', json.loads(result))
        self.stop.clear()
        with mock.patch.object(self.extras.results, 'selection', return_value=(self.info, [self.opt], 0)), \
                mock.patch.object(core, 'has_danmaku', return_value=True):
            result = self.stalled(lambda: self.extras.danmaku_prepare('test', 0, self.tmp, callback=self.cb))
        self.assertIn('error', json.loads(result))
        self.assertEqual(os.listdir(self.tmp), [])

    def test_incomplete_danmaku_is_not_an_attachment(self):
        from app import danmaku
        with open(os.path.join(self.tmp, 'dm.danmaku.xml.part'), 'wb') as f:
            f.write(b'<i/>')
        with mock.patch.object(self.extras.results, 'selection', return_value=(self.info, [self.opt], 0)), \
                mock.patch.object(core, 'has_danmaku', return_value=True), \
                mock.patch.object(self.ydl, 'process_ie_result', return_value={}), \
                mock.patch.object(danmaku, 'layout', return_value={'items': []}) as layout:
            result = self.extras.danmaku_prepare('test', 0, self.tmp, callback=self.cb)
        self.assertIn('error', json.loads(result))
        layout.assert_not_called()

    def test_subtitle_timeout_preserves_download_and_warns(self):
        video = os.path.join(self.tmp, 'finished.mp4')
        with open(video, 'wb') as f:
            f.write(b'video')
        with mock.patch.object(self.extras.results, 'selection', return_value=(self.info, [self.opt], 0)), \
                mock.patch.object(self.extras, '_EXTRA_TIMEOUT', 0.15), \
                mock.patch.object(self.b, '_download_option', return_value=([video], [])):
            result = json.loads(self.stalled(lambda: self.b.download('test', 0, self.tmp, self.cb), cancel=False))
        self.assertEqual(result['files'], [video])
        self.assertEqual(result['subs'], [])
        self.assertIn('字幕', result['note'])
        with open(video, 'rb') as f:
            self.assertEqual(f.read(), b'video')

    def test_cover_timeout_never_writes_late(self):
        with mock.patch.object(self.extras, '_EXTRA_TIMEOUT', 0.15, create=True):
            result = self.stalled(lambda: self.extras.cover('test', self.tmp), cancel=False)
        self.assertIn('error', json.loads(result))
        self.assertEqual(os.listdir(self.tmp), [])

    def test_incomplete_subtitle_is_not_an_attachment(self):
        def broken(*a, **kw):
            with open(os.path.join(self.tmp, 'subs.zh.srt.part'), 'wb') as f:
                f.write(b'partial')
            raise OSError('offline')
        with mock.patch.object(self.ydl, 'process_ie_result', broken):
            self.assertEqual(self.extras._download_subs(self.info, self.opt, self.tmp, self.cb), [])
            complete = os.path.join(self.tmp, 'subs.zh.srt')
            with open(complete, 'wb') as f:
                f.write(b'finished')
            subs = self.extras._download_subs(self.info, self.opt, self.tmp, self.cb)
            self.assertEqual([s['path'] for s in subs], [complete])


@needs('yt_dlp')
class VideoRestoreTest(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        from app.history import History, video_key
        self.b = b
        core.yt()
        self.h = History(':memory:')
        self.addCleanup(self.h.conn.close)
        self.tmp = tempfile.TemporaryDirectory(dir=_TMP)
        self.addCleanup(self.tmp.cleanup)
        self.cb = mock.Mock()
        self.cb.is_cancelled.return_value = False
        self.net = _FakeNet()
        self.addCleanup(self.net.srv.close)
        self.d = self.tmp.name
        self.fs = self.net.formats('direct')
        self.fs[0].update(width=3840, height=2160, filesize=self.net.SIZE)
        self.url = 'https://example.invalid/watch?private=secret'
        self.i = dict(id='video', title='Test', extractor_key='DouyinShare', webpage_url=self.url, formats=self.fs)
        self.opts = [core.QualityOption(q, q, q, 'video', res=h, streams=[(q, self.net.SIZE)]) for q, h in [('hi', 2160), ('lo', 720)]]
        self.choice = b.results._choice(self.opts[0])
        self.key = b.results.remember((self.i, self.opts))
        self.addCleanup(b.release_result, self.key)
        self.rid = self.h.add_parse('video', video_key(self.i), 'Test', '', '', self.url)
        for p in (mock.patch.object(b, '_history', self.h), mock.patch.object(b, '_core', core),
                  mock.patch.object(core, 'extract', return_value=self.i),
                  mock.patch.object(b, '_phone_options', lambda i: (i, self.opts))):
            p.start()
            self.addCleanup(p.stop)

    def restore(self, token):
        r = json.loads(self.b.video_resume(token, self.d, self.cb))
        if 'key' in r:
            self.addCleanup(self.b.release_result, r['key'])
        return r

    def test_history(self):
        n = self.b.history_add(self.key, self.choice, 'content://media/1', 42)
        self.assertIsInstance(n, int)
        self.assertEqual(json.loads(self.b.history_item(n))['filepath'], 'content://media/1')
        self.b.history_delete(n)
        self.assertFalse(json.loads(self.b.history_item(n)))

    def test_choice_and_identity(self):
        token = self.b.video_resume_token(self.key, self.choice)
        self.assertTrue(token)
        self.assertNotRegex(token, r'secret|127\.0|https?://|watch|\.invalid')
        self.assertEqual(self.restore(token)['choice'], self.choice)
        core.extract.return_value = dict(self.i, id='other')
        self.assertIn('error', self.restore(token))
        core.extract.return_value = dict(self.i, formats=[dict(self.fs[0], height=1080)])
        self.assertIn('error', self.restore(token))
        core.extract.return_value = dict(self.i, formats=[dict(self.fs[0], filesize=40)])
        self.assertIn('error', self.restore(token))
        self.assertIn('error', self.restore('broken'))
        core.extract.reset_mock()
        self.cb.is_cancelled.return_value = True
        self.assertTrue(self.restore(token)['cancelled'])
        self.cb.is_cancelled.return_value = False
        self.b.parse_delete(self.rid)
        self.assertIn('error', self.restore(token))
        core.extract.assert_not_called()

    def test_no_silent_fallback(self):
        with mock.patch.object(self.b, '_download_option', side_effect=ValueError('bad data')) as fetch:
            r = json.loads(self.b.download(self.key, self.choice, self.d, self.cb))
        self.assertIn('error', r)
        self.assertEqual({c.args[1].res for c in fetch.call_args_list}, {2160})

    def test_refresh_cannot_swap_quality(self):
        core.extract.return_value = dict(self.i, formats=[dict(self.fs[0], height=1080)])
        self.assertIsNone(self.b._refresh_info(self.key, self.opts[0], self.cb))
        self.assertEqual(self.b.results.video(self.key)[0]['formats'][0]['height'], 2160)

    def test_phone_starts_from_ranked_node(self):
        """测速排在最后的地址只作备用。快节点中途失效时仍允许换过去。"""
        from pathlib import Path
        import bridge_download
        from .support import _urlopen
        first, spare = 'http://fast.invalid/a', 'http://backup.invalid/a'
        f = dict(self.fs[0], url=spare, url_candidates=[spare, first])
        info = dict(self.i, extractor_key='BiliBili')
        known = {'fast.invalid': 1000000, 'backup.invalid': -1}
        for fail in (False, True):
            requests = []

            def open_url(url, headers):
                probe = headers.get('Range') == 'bytes=0-0'
                if not probe:
                    requests.append(url)
                    if (url == first) == fail:
                        raise OSError('当前节点不可用')
                resp = _urlopen(self.fs[0]['url'], headers)
                resp.url = url
                return resp

            with mock.patch.object(core, 'ydl_opener', return_value=open_url), mock.patch.object(self.b, '_connections', 4):
                path, _ = bridge_download._fast_download(info, f, str(fail), self.d, self.cb, lambda *_: None, known, lambda *_: None)
            self.assertEqual(Path(path).read_bytes(), self.net.data['hi'])
            self.assertIn(first, requests)
            self.assertEqual(spare in requests, fail)

    def test_wrong_video_size(self):
        self.fs[0]['filesize'] += 1
        result = json.loads(self.b.download(self.key, self.choice, self.d, self.cb, False))
        self.assertIn('error', result)
        self.assertFalse(os.listdir(self.d))
        core.extract.assert_called_once()

    def test_swapped_during_download(self):
        from pathlib import Path
        root = Path(self.d)
        (root / '.job-owner').write_bytes(b'our job')
        path = root / 'video.hi.mp4.part'
        def swap(done, *_):
            if done == self.net.SIZE and path.exists() and not (root / 'old').exists():
                path.rename(root / 'old')
                path.write_bytes(b'keep')
        self.cb.on_progress.side_effect = swap
        result = json.loads(self.b.download(self.key, self.choice, self.d, self.cb, False))
        self.assertTrue(result.get('restart'))
        self.assertEqual(path.read_bytes(), b'keep')

    def test_unknown_finished_stream(self):
        from pathlib import Path
        root = Path(self.d)
        (root / '.job-owner').write_bytes(b'our job')
        path = root / 'video.hi.mp4'
        path.write_bytes(b'keep')
        result = json.loads(self.b.download(self.key, self.choice, self.d, self.cb, False))
        self.assertTrue(result.get('restart'))
        self.assertEqual(path.read_bytes(), b'keep')


    def test_swapped_part_before_continue(self):
        from pathlib import Path
        from app import fastdl
        from bridge_resume import resource
        root = Path(self.d)
        (root / '.job-owner').write_bytes(b'our job')
        path = root / 'video.hi.mp4.part'
        state = str(path) + '.vdstate'
        path.write_bytes(self.net.data['hi'])
        transfer = fastdl.FastDownloader([], {}, str(path), None, bind_part=True, resource=resource(self.i, 'hi'))
        transfer.etag = '"original"'
        with open(state, 'w') as f:
            json.dump(transfer.progress_data(self.net.SIZE, [[0, self.net.SIZE, 4096]]), f)
        path.rename(root / 'old')
        path.write_bytes(b'x' * self.net.SIZE)
        with mock.patch.object(fastdl, '_strong_tag', return_value=transfer.etag):
            result = json.loads(self.b.download(self.key, self.choice, self.d, self.cb, False))
        self.assertTrue(result.get('restart'))
        self.assertEqual(path.read_bytes(), b'x' * self.net.SIZE)

    def test_restart_between_direct_streams(self):
        from pathlib import Path
        self.net.data['a'] = self.net.data['lo']
        self.opts[0].streams.append(('a', self.net.SIZE))
        self.choice = self.b.results._choice(self.opts[0])
        root = Path(self.d)
        (root / '.job-owner').write_bytes(b'our job')
        token = self.b.video_resume_token(self.key, self.choice)
        stop = threading.Event()
        self.cb.on_progress.side_effect = lambda done, *_: stop.set() if done > self.net.SIZE else None
        self.cb.is_cancelled.side_effect = stop.is_set
        with mock.patch.object(self.b, '_connections', 1):
            r = json.loads(self.b.download(self.key, self.choice, self.d, self.cb, False))
        self.assertTrue(r['cancelled'])
        stop.clear()
        self.cb.on_progress.side_effect = None
        self.b._halfway.pop(self.d, None)
        video = root / 'video.hi.mp4.part'
        self.assertEqual(video.read_bytes(), self.net.data['hi'])
        self.assertTrue((root / 'video.a.mp4.part').is_file())
        r = self.restore(token)
        self.assertFalse(r['restart'])
        self.net.asked.clear()
        out = json.loads(self.b.download(r['key'], r['choice'], self.d, self.cb, False))
        self.assertNotIn('error', out)
        self.assertEqual([Path(path).read_bytes() for path in out['files']], [self.net.data[q] for q in ('hi', 'a')])
        self.assertFalse(any(q == 'hi' for q, *_ in self.net.asked))
        video.write_bytes(b'other')
        self.assertTrue(self.restore(token)['restart'])
        self.assertEqual(video.read_bytes(), b'other')


    def test_phone_without_hard_links(self):
        from pathlib import Path
        root = Path(self.d)
        (root / '.job-owner').write_bytes(b'our job')
        other = root.parent / (root.name + '.other')
        other.write_bytes(b'other task')
        self.addCleanup(other.unlink)
        token = self.b.video_resume_token(self.key, self.choice)
        with mock.patch.object(os, 'link', side_effect=PermissionError('blocked by device')):
            out = json.loads(self.b.download(self.key, self.choice, self.d, self.cb, False))
        self.assertNotIn('error', out)
        self.assertEqual(out['ext'], 'mp4')
        saved = Path(out['files'][0])
        self.assertEqual(saved.read_bytes(), self.net.data['hi'])
        self.assertFalse(self.restore(token)['restart'])
        self.net.asked.clear()
        out = json.loads(self.b.download(self.key, self.choice, self.d, self.cb, False))
        self.assertEqual(Path(out['files'][0]), saved)
        self.assertFalse(self.net.asked)
        clash = root / 'video.hi.mp4'
        clash.write_bytes(b'foreign')
        self.assertTrue(self.restore(token)['restart'])
        self.assertTrue(json.loads(self.b.download(self.key, self.choice, self.d, self.cb, False))['restart'])
        self.assertEqual(clash.read_bytes(), b'foreign')
        self.assertEqual(saved.read_bytes(), self.net.data['hi'])
        self.assertEqual(other.read_bytes(), b'other task')

    def test_ctts_before_completion_stamp(self):
        from pathlib import Path
        from app import extractors
        root = Path(self.d)
        (root / '.job-owner').write_bytes(b'our job')
        self.i['extractor_key'] = 'Twitter'
        self.net.data['hi'] = b'\0\0\0\x10ctts\0\0\0\1\0\0\0\0' + self.net.data['hi'][16:]
        real_fix = extractors.fix_mp4_ctts

        def fix(path):
            if real_fix(path):
                os.utime(path, (1700000000, 1700000000))

        with mock.patch.object(extractors, 'fix_mp4_ctts', side_effect=fix):
            out = json.loads(self.b.download(self.key, self.choice, self.d, self.cb, False))
        self.assertEqual(Path(out['files'][0]).read_bytes()[8:12], bytes(4))
        from bridge_resume import completed
        self.assertTrue(completed(out['files'][0], self.i, self.fs[0], 'hi'))

    def test_legacy_completed_stream(self):
        from pathlib import Path
        from bridge_resume import remember_completed
        root = Path(self.d)
        (root / '.job-owner').write_bytes(b'our job')
        original = root / 'video.hi.mp4'
        original.write_bytes(self.net.data['hi'])
        remember_completed(str(original), self.i, self.fs[0], 'hi')
        token = self.b.video_resume_token(self.key, self.choice)
        self.assertFalse(self.restore(token)['restart'])
        out = json.loads(self.b.download(self.key, self.choice, self.d, self.cb, False))
        self.assertEqual(out['ext'], 'mp4')
        self.assertEqual(Path(out['files'][0]), original)
        self.assertFalse(self.net.asked)
        self.assertEqual(original.read_bytes(), self.net.data['hi'])

    def test_direct_metadata_may_be_estimated(self):
        from pathlib import Path
        (Path(self.d) / '.job-owner').write_bytes(b'our job')
        self.i['extractor_key'] = 'Generic'
        self.fs[0]['filesize'] += 1
        result = json.loads(self.b.download(self.key, self.choice, self.d, self.cb, False))
        self.assertNotIn('error', result)
        self.assertEqual(Path(result['files'][0]).read_bytes(), self.net.data['hi'])


    def test_restore_partial(self):
        from pathlib import Path
        token = self.b.video_resume_token(self.key, self.choice)
        root = Path(self.d)
        (root / '.job-owner').write_bytes(b'our job')
        self.assertFalse(self.b._half_done(self.d))
        stop = threading.Event()
        self.cb.on_progress.side_effect = lambda done, *_: stop.set() if done > 0 else None
        self.cb.is_cancelled.side_effect = stop.is_set
        with mock.patch.object(self.b, '_connections', 1):
            self.b.download(self.key, self.choice, self.d, self.cb, False)
        stop.clear()
        self.cb.on_progress.side_effect = None
        part, = root.glob('*.part')
        other = root / 'user'
        other.write_bytes(b'keep')
        self.assertTrue(self.restore(token)['restart'])
        self.assertEqual(other.read_bytes(), b'keep')
        other.unlink()
        r = self.restore(token)
        self.assertFalse(r['restart'])
        old = part.rename(root / 'old')
        part.write_bytes(old.read_bytes())
        other_dir = Path(self.tmp.name).parent
        with tempfile.TemporaryDirectory(dir=other_dir) as temp:
            saved = old.rename(Path(temp) / 'saved')
            self.assertTrue(self.restore(token)['restart'])
            part.unlink()
            saved.rename(part)
        out = json.loads(self.b.download(r['key'], r['choice'], self.d, self.cb, False))
        self.assertEqual(Path(out['files'][0]).read_bytes(), self.net.data['hi'])
        self.assertEqual((root / '.job-owner').read_bytes(), b'our job')


class _FakeNet:
    """假的网站和网络：两个清晰度（hi / lo）和单独的声音（a），直链、HLS、DASH 三种给法。能在下到一半时出各种毛病：
    mode：'' 正常 / 'drop' 一连上就断（断网）/ 503、429 服务器忙 / 不管要什么都给登录网页（公共 Wi-Fi）：'page'、
    'bare' 没写类型的、'static' 跳转到支持分段的静态网页
    ip：手机现在的出口 IP。地址里带着解析时的 IP，对不上就 403（YouTube 这样）"""
    SIZE, SEGS, SEG = 12_000_000, 60, 20_000
    PAGE = ('<!DOCTYPE html><html><body>请先登录 Wi-Fi' + ' ' * 1500 + '</body></html>').encode()

    def __init__(self):
        self.lock = threading.Lock()
        self.data = {q: os.urandom(self.SIZE) for q in ('hi', 'lo')}
        self.parts = {q: [bytes([i]) + os.urandom(self.SEG - 1) for i in range(self.SEGS)] for q in ('hi', 'lo', 'a')}
        self.mode, self.ip, self.refused = '', 0, 0
        self.at = []                # [(直链一共发了多少字节时, 做什么)]
        self.before = lambda q, name: None      # 每个请求回答之前
        self.gone = set()           # 服务器上没有的片
        self.cut = set()            # 一要这几片就断开（网络是好的）
        self.soft = set()           # 这几片（或者这个清晰度）给的是网页，不是 404
        self.empty = set()          # 这几片是空的
        self.init = b''             # 头部单独放（#EXT-X-MAP）
        self.tail_cut = ''          # 这个清晰度的后半截给不出来（网络是好的）
        self.hates_range = False    # 请求里有 Range 就断开
        self.page_if_range = False  # 请求里有 Range 就给网页
        self.free_list = False      # 换了出口 IP，列表（m3u8）还拿得到，只有分片 403
        self.sent = {'hi': 0, 'lo': 0, 'a': 0}
        self.asked = []
        self.srv = _Server(self.handle)
        self.srv.srv.socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)      # 发数据的缓冲也改小，见 _small_buffer

    def formats(self, kind, ip=0):
        base, out = f'http://127.0.0.1:{self.srv.port}/{ip}', []
        for q in ('hi', 'lo', 'a'):
            f = {'format_id': q, 'ext': 'mp4', 'vcodec': 'none' if q == 'a' else 'avc1', 'acodec': 'mp4a'}
            if kind == 'direct':
                f.update(url=f'{base}/{q}/v.mp4', protocol='http')
            elif kind == 'hls':
                f.update(url=f'{base}/{q}/i.m3u8', protocol='m3u8_native')
            else:
                f.update(url=f'{base}/{q}/i.m3u8', protocol='http_dash_segments',
                         fragments=[{'url': f'{base}/{q}/s{i}', 'duration': 4.0} for i in range(self.SEGS)])
            out.append(f)
        return out

    @staticmethod
    def drop(h):
        h.close_connection = True
        try:
            h.connection.shutdown(2)
        except OSError:
            pass

    @staticmethod
    def reply(h, code, body=b'', ctype='video/mp4', extra=()):
        h.send_response(code)
        for k, v in (('Content-Type', ctype), ('Content-Length', str(len(body))), *extra):
            h.send_header(k, v)
        h.end_headers()

    def page(self, h, ctype, rng=''):
        m, size = re.match(r'bytes=(\d+)-(\d*)', rng), len(self.PAGE)
        a, z = (int(m[1]), min(int(m[2] or size), size - 1)) if m else (0, size - 1)
        if a >= size:
            return self.reply(h, 416, ctype=ctype)
        h.send_response(206 if m else 200)
        if ctype:
            h.send_header('Content-Type', ctype)
        h.send_header('Content-Length', str(z - a + 1))
        if m:
            h.send_header('Content-Range', f'bytes {a}-{z}/{size}')
        h.end_headers()
        h.wfile.write(self.PAGE[a:z + 1])

    def handle(self, h, _n):
        rng = h.headers.get('Range') or ''
        if h.path == '/login.html':
            return self.page(h, 'text/html', rng)
        _, ip, q, name = h.path.split('/')
        self.before(q, name)
        with self.lock:
            mode = self.mode
            self.refused += bool(mode)
            self.asked.append((q, name, rng))
        if mode == 'drop' or name in self.cut or self.hates_range and rng:
            return self.drop(h)
        if mode == 'static':
            return self.reply(h, 302, extra=[('Location', f'http://127.0.0.1:{self.srv.port}/login.html')])
        if mode in ('page', 'bare') or not mode and (name in self.soft or q in self.soft or self.page_if_range and rng):
            return self.page(h, '' if mode == 'bare' else 'text/html; charset=utf-8')
        if mode or int(ip) != self.ip and not (self.free_list and name == 'i.m3u8') or name in self.gone:
            return self.reply(h, mode or (404 if name in self.gone else 403))
        if name in self.empty:
            return self.reply(h, 200)
        if name == 'v.mp4':
            m, size = re.match(r'bytes=(\d+)-(\d*)', rng), self.SIZE
            a, z = (int(m[1]), min(int(m[2] or size), size - 1)) if m else (0, size - 1)
            body, off = memoryview(self.data[q])[a:z + 1], a
            self.reply(h, 206 if m else 200, body, extra=[('Content-Range', f'bytes {a}-{z}/{size}')] if m else ())
        else:
            off = 0
            body = self.init if name == 'init' else self.parts[q][int(name[1:])] if name[0] == 's' else (
                '#EXTM3U\n#EXT-X-TARGETDURATION:4\n' + '#EXT-X-MAP:URI="init"\n' * bool(self.init)
                + ''.join(f'#EXTINF:4,\ns{i}\n' for i in range(self.SEGS)) + '#EXT-X-ENDLIST\n').encode()
            self.reply(h, 200, body)
        for i in range(0, len(body), 65536):
            with self.lock:
                if self.mode or int(ip) != self.ip and not self.free_list or self.tail_cut == q and off + i >= self.SIZE // 2:
                    return self.drop(h)
                self.sent[q] += len(body[i:i + 65536])
                if self.at and sum(self.sent.values()) >= self.at[0][0]:
                    self.at.pop(0)[1]()
            h.wfile.write(body[i:i + 65536])


@needs('yt_dlp')
@slow_suite
class PhoneOfflineTest(unittest.TestCase):
    """手机版下到一半网络出毛病（换 Wi-Fi、VPN 重连、服务器忙）：等一会儿接着下，已经下好的不重下、不换清晰度、一片都不能少；
    一直连不上才报错，下好的留着"""
    WAIT = '网络没有反应，正在重新连接'

    def setUp(self):
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        self.b, self.net = b, _FakeNet()
        self.addCleanup(self.net.srv.close)
        self.dir = tempfile.mkdtemp(dir=_TMP)
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.addCleanup(b._halfway.clear)
        self.stages, self.dones, self.said = [], [], 0
        self.back_after = 0         # 卡片上说了几次「正在重新连接」以后，网络恢复正常
        self.stop = lambda: False
        from app import fastdl
        real, base = time.sleep, core.base_options
        core.yt()
        from yt_dlp.networking.exceptions import TransportError
        for p in (mock.patch.object(b, '_core', core), mock.patch.object(b, '_download_subs', lambda *a: []),
                  mock.patch.object(socket.socket, 'connect', _small_buffer),
                  mock.patch.object(core, 'extract', mock.Mock(side_effect=TransportError('getaddrinfo failed'))),     # 重新解析：默认连不上
                  mock.patch.object(core, '_retry_sleep', lambda n: 0.01),
                  mock.patch.object(fastdl, 'RETRY_STEP', 0.01),  # 分段退避改用事件等待，下面的 sleep 替身不再覆盖
                  mock.patch.object(core, 'base_options', lambda *a, **k: dict(base(*a, **k), fixup='never')),
                  mock.patch.object(time, 'sleep', lambda sec: real(min(sec, 0.01)))):
            p.start()
            self.addCleanup(p.stop)

    def say(self, stage):
        if stage == self.WAIT or stage.endswith('等一会儿接着下'):
            self.said += 1
            if self.said == self.back_after:
                self.net.mode = ''

    def run_phone(self, kind='direct', options=2, audio=False):
        size = self.net.SIZE if kind == 'direct' else self.net.SEGS * self.net.SEG

        def opt(tag, res, q):
            return core.QualityOption(tag, tag, q, 'video', res=res, streams=[(q, size)] + ([('a', size)] if audio else []))
        self.b._infos['off'] = ({'id': 'v', 'title': 'v', 'extractor': 't', 'extractor_key': 'T', 'webpage_url': 'http://x/v',
                                 'duration': 4 * self.net.SEGS, 'formats': self.net.formats(kind)},
                                [opt('1080p', 1080, 'hi'), opt('720p', 720, 'lo')][:options])
        self.addCleanup(self.b._infos.pop, 'off', None)
        return self.again()

    def again(self):
        """同一个任务接着下（暂停后继续、失败后点「重试」）"""
        outer = self

        class _Cb:
            def on_progress(self, done, total, speed, stage):
                outer.stages.append(stage)
                outer.dones.append(done)
                outer.say(stage)

            def is_cancelled(self):
                return outer.stop()
        return json.loads(self.b.download('off', 0, self.dir, _Cb()))

    def complete(self, r, kind='direct', audio=False):
        """选的那个清晰度，一个字节不少"""
        self.assertNotIn('error', r)
        self.assertEqual((r['tag'], r['fallback'], r['note']), ('1080p', '', ''))
        want = [self.net.data['hi'] if kind == 'direct' else self.net.init + b''.join(self.net.parts['hi'])] + (
            [b''.join(self.net.parts['a'])] if audio else [])
        for path, data in zip(r['files'], want, strict=True):
            with open(path, 'rb') as f:
                self.assertTrue(f.read() == data, f'{path} 的内容不对')
        self.assertFalse([x for x in self.stages if x.startswith('换成')])

    def drop_at(self, size, mode='drop'):
        self.net.at.append((size, lambda: setattr(self.net, 'mode', mode)))

    # ---------------------------------------------------------- 直链

    def test_network_comes_back(self):
        self.drop_at(6_000_000)
        self.back_after = 3
        self.complete(self.run_phone())
        self.assertLess(self.net.sent['hi'], 18_000_000)                    # 从头下的话至少要发 1800 万字节
        cut = next(i for i, d in enumerate(self.dones) if d > 3_000_000)
        self.assertGreater(min(self.dones[cut:]), 2_000_000)                # 进度没有回到 0

    def test_network_never_comes_back_then_retry(self):
        self.drop_at(6_000_000)
        with mock.patch.object(self.b, '_NET_WAIT', -1):
            r = self.run_phone()
        self.assertTrue(r['error'].startswith('网络连接失败'), r)
        self.assertTrue(self.b._half_done(self.dir))
        self.net.mode, self.dones = '', []                                  # 网络好了，用户点「重试」
        self.complete(self.again())
        self.assertLess(self.net.sent['hi'], 18_000_000)
        self.assertGreater(self.dones[0], 2_000_000)                        # 一开始就从原来的地方显示

    def test_no_network_at_the_start(self):
        """一开始就连不上：等网络好了还是选的那个清晰度、还是多连接；只断一下的也一样"""
        for says in (1, 5):
            with self.subTest(says=says):
                self.net.mode, self.back_after, self.said = 'drop', says, 0
                self.net.asked.clear()
                self.complete(self.run_phone())
                self.assertGreater(sum(r.startswith('bytes=') and r != 'bytes=0-0' for _q, _n, r in self.net.asked), 3)
                self.b._clear_dir(self.dir)

    def test_address_expires_twice(self):
        """地址绑着出口 IP：换了两次网络，其中一次重新解析时还没连上"""
        fails = [1]

        def extract(opts, url, **kw):
            if fails.pop() if fails else 0:
                from yt_dlp.networking.exceptions import TransportError
                raise TransportError('Network is unreachable')
            return {'id': 'v', 'title': 'v', 'webpage_url': url, 'formats': self.net.formats('direct', self.net.ip)}
        self.net.at += [(3_000_000, lambda: setattr(self.net, 'ip', 1)), (8_000_000, lambda: setattr(self.net, 'ip', 2))]
        with mock.patch.object(core, 'extract', extract), mock.patch.object(self.b, '_phone_options', lambda info: (info, [])):
            self.complete(self.run_phone())
        self.assertLess(self.net.sent['hi'], 18_000_000)

    def test_this_quality_cannot_be_finished(self):
        """网络是好的、就是这个清晰度的后半截给不出来：换低一档下完，不能一直等"""
        self.net.tail_cut = 'hi'
        r = self.run_phone()
        self.assertEqual((r.get('tag'), r.get('fallback')), ('720p', '1080p'), r)
        with open(r['files'][0], 'rb') as f:
            self.assertTrue(f.read() == self.net.data['lo'])

    def test_server_is_busy(self):
        for code, text in ((503, '服务器出错（503），等一会儿接着下'), (429, '请求太频繁，等一会儿接着下')):
            with self.subTest(code=code):
                self.drop_at(sum(self.net.sent.values()) + 6_000_000, code)
                self.back_after, self.said, before = 2, 0, self.net.sent['hi']
                self.complete(self.run_phone())
                self.assertIn(text, self.stages)
                self.assertLess(self.net.sent['hi'] - before, 18_000_000)
                self.b._clear_dir(self.dir)

    def test_wifi_login_page(self):
        """连上了要登录的公共 Wi-Fi：不能把登录网页存成视频，也不能盖掉下了一半的"""
        for at, mode in itertools.product((0, 6_000_000), ('page', 'bare', 'static')):
            with self.subTest(at=at, mode=mode):
                if at:
                    self.drop_at(sum(self.net.sent.values()) + at, mode)
                else:
                    self.net.mode = mode
                self.back_after, self.said, before = 2, 0, self.net.sent['hi']
                self.complete(self.run_phone())
                self.assertLess(self.net.sent['hi'] - before, 18_000_000)
                self.b._clear_dir(self.dir)

    def test_quality_is_always_a_page(self):
        """这个清晰度的地址给的总是网页（不是 Wi-Fi 的事，别的清晰度好好的）：换低一档，不能把网页存下来"""
        self.net.soft = {'hi'}
        r = self.run_phone()
        self.assertEqual((r.get('tag'), r.get('fallback')), ('720p', '1080p'), r)
        with open(r['files'][0], 'rb') as f:
            self.assertTrue(f.read() == self.net.data['lo'])

    def reparse(self, kind='direct', fails=(), have=('hi', 'lo', 'a')):
        """重新解析：前几次抛 fails 里的异常，之后给新地址（have：新的里还有哪几个格式）"""
        left, calls = list(fails), []

        def extract(opts, url, **kw):
            calls.append(url)
            if left:
                raise left.pop(0)
            return {'id': 'v', 'title': 'v', 'webpage_url': url, 'duration': 240,
                    'formats': [f for f in self.net.formats(kind, self.net.ip) if f['format_id'] in have]}
        for p in (mock.patch.object(core, 'extract', extract), mock.patch.object(self.b, '_phone_options', lambda info: (info, []))):
            p.start()
            self.addCleanup(p.stop)
        return calls

    def test_site_refuses_to_parse_again(self):
        """地址过期，重新解析时网站要验证「不是机器人」：已经下好的留着，说清楚原因，换了节点点「重试」接着下"""
        from yt_dlp.utils import DownloadError
        self.reparse(fails=[DownloadError('ERROR: [youtube] v: Sign in to confirm you are not a bot')])
        self.net.at.append((8_000_000, lambda: setattr(self.net, 'ip', 1)))
        r = self.run_phone()
        self.assertIn('拦截了当前网络', r['error'])
        self.assertTrue(self.b._half_done(self.dir))
        before = self.net.sent['hi']
        self.complete(self.again())
        self.assertLess(self.net.sent['hi'] - before, 9_000_000)

    def test_quality_is_gone_after_parsing_again(self):
        """地址过期，重新解析后没有这个清晰度了：换低一档，用的是新地址"""
        calls = self.reparse(have=('lo', 'a'))
        self.net.at.append((6_000_000, lambda: setattr(self.net, 'ip', 1)))
        r = self.run_phone()
        self.assertEqual((r.get('tag'), r.get('fallback'), len(calls)), ('720p', '1080p', 1), r)

    def test_every_quality_is_gone_after_parsing_again(self):
        """重新解析以后原来的清晰度一个都没有了：换哪一档都下不了，已经下好的要留着"""
        calls = self.reparse(have=('a',))
        self.net.at.append((8_000_000, lambda: setattr(self.net, 'ip', 1)))
        r = self.run_phone()
        self.assertIn('403', r['error'])
        self.assertEqual(len(calls), 1)
        self.assertTrue(self.b._half_done(self.dir))
        self.net.ip, before = 0, self.net.sent['hi']        # 过一会儿又能下了，点「重试」
        self.complete(self.again())
        self.assertLess(self.net.sent['hi'] - before, 9_000_000)

    def test_range_gives_a_page(self):
        """请求里带 Range 就给网页、不带才给视频的服务器：单连接能下，不能当成登录网页"""
        self.net.page_if_range = True
        self.complete(self.run_phone())

    def test_cancel_while_parsing_again(self):
        """重新解析时网站不回应：点了取消马上停，已经下好的留着（暂停也是这样停的）"""
        hold, started = threading.Event(), threading.Event()
        self.addCleanup(hold.set)
        with mock.patch.object(core, 'extract', lambda *a, **k: started.set() or hold.wait(30)):
            self.net.at.append((6_000_000, lambda: setattr(self.net, 'ip', 1)))
            self.stop = started.is_set
            t0 = time.monotonic()
            r = self.run_phone()
        self.assertTrue(r.get('cancelled'), r)
        self.assertLess(time.monotonic() - t0, 10)
        self.assertIn(self.dir, self.b._halfway)

    def test_server_that_hates_range(self):
        """请求里有 Range 就断开的服务器：网络是好的，改用单连接下"""
        self.net.hates_range = True
        for options in (1, 2):
            with self.subTest(options=options):
                self.complete(self.run_phone(options=options))
                self.b._clear_dir(self.dir)

    def test_single_connection_can_be_resumed(self):
        """单连接下了一半的，接着下时换成多连接补剩下的"""
        with open(os.path.join(self.dir, 'v.hi.mp4.part'), 'wb') as f:
            f.write(self.net.data['hi'][:7_000_000])
        self.complete(self.run_phone())
        ranges = [rng for q, _, rng in self.net.asked if q == 'hi' and rng != 'bytes=0-0']      # 0-0：只是问文件多大
        spans = [tuple(map(int, r[6:].split('-'))) for r in ranges]
        samples = [(a, b) for a, b in spans if a < 7_000_000]
        self.assertEqual(sum(b - a + 1 for a, b in samples), 3 * 128)  # 没有进度文件，只核对头、中、尾
        self.assertEqual(min(a for a, b in spans if (a, b) not in samples), 7_000_000)
        self.assertGreaterEqual(min(self.dones), 7_000_000)

    # ---------------------------------------------------------- 分片

    def trap(self, seg=20, q='hi'):
        """第 seg 片正在下的时候断网；它后面的几片已经下好了，在磁盘上等着合并"""
        later, sent = threading.Event(), set()

        def before(qq, name):
            if qq != q or name[0] != 's' or self.net.mode:
                return
            sent.add(int(name[1:]))
            if seg + 4 in sent:
                later.set()
            if int(name[1:]) == seg and later.wait(5):
                self.net.mode, self.net.before = 'drop', lambda *a: None
        self.net.before = before

    def test_segments_lose_nothing(self):
        for kind in ('hls', 'dash'):
            with self.subTest(kind=kind):
                self.trap()
                self.back_after, self.said = 2, 0
                self.complete(self.run_phone(kind), kind)
                self.assertEqual(self.said, 2)
                self.b._clear_dir(self.dir)

    def test_audio_after_video_is_complete(self):
        """画面已经下完、声音刚开始时断网：画面不能重下"""
        self.trap(0, 'a')
        self.back_after = 2
        self.complete(self.run_phone('hls', audio=True), 'hls', True)
        self.assertEqual(self.net.sent['hi'], self.net.SEGS * self.net.SEG + len(self.playlist()))
        self.assertEqual(self.net.sent['lo'], 0)

    def playlist(self):
        return '#EXTM3U\n#EXT-X-TARGETDURATION:4\n' + ''.join(f'#EXTINF:4,\ns{i}\n' for i in range(self.net.SEGS)) + '#EXT-X-ENDLIST\n'

    def test_segments_behind_login_page(self):
        """下到第 20 片时连上了要登录的 Wi-Fi，之后每个请求（m3u8 也是）都回登录网页：不能混进视频里，也不能当成下完了"""
        def before(_q, name):
            if name == 's20' and not self.said:
                self.net.mode = 'page'
        for kind in ('hls', 'dash'):
            with self.subTest(kind=kind):
                self.net.before, self.back_after, self.said = before, 2, 0
                self.complete(self.run_phone(kind), kind)
                self.b._clear_dir(self.dir)

    def test_bad_segment_is_still_skipped(self):
        """网络是好的、就是某一片下不下来：跳过它，把别的都下完，并告诉用户（断网时不跳过，见上面几个）"""
        for kind in ('hls', 'dash'):
            for why, note in (('gone', '服务器上缺了 1 小段视频（约 4 秒），已跳过'),
                              ('cut', '有 1 小段视频（约 4 秒）一直下不下来，已跳过；想要完整的可以过会儿重新下载')):
                with self.subTest(kind=kind, why=why):
                    self.net.gone, self.net.cut = {'s12'} if why == 'gone' else set(), {'s12'} if why == 'cut' else set()
                    r = self.run_phone(kind)
                    self.assertEqual((r.get('tag'), r.get('note')), ('1080p', note), r)
                    with open(r['files'][0], 'rb') as f:
                        self.assertTrue(f.read() == b''.join(p for i, p in enumerate(self.net.parts['hi']) if i != 12))
                    self.b._clear_dir(self.dir)

    def test_segment_is_a_page_or_empty(self):
        """缺的那一片给的是网页（跳到首页）、或者是空的，不是 404：也跳过，不能当成断网一直等"""
        for kind, what in itertools.product(('hls', 'dash'), ('soft', 'empty')):
            with self.subTest(kind=kind, what=what):
                self.net.soft, self.net.empty = set(), set()
                setattr(self.net, what, {'s55'})
                r = self.run_phone(kind)
                self.assertEqual((r.get('tag'), r.get('note')), ('1080p', '有 1 小段视频（约 4 秒）一直下不下来，已跳过；想要完整的可以过会儿重新下载'), r)
                with open(r['files'][0], 'rb') as f:
                    self.assertTrue(f.read() == b''.join(p for i, p in enumerate(self.net.parts['hi']) if i != 55))
                self.b._clear_dir(self.dir)

    def test_header_segment_is_not_repeated(self):
        """头部单独放的 HLS（fMP4）：断网，刚连上又断一次。头部不能重复，前面下好的也不能再来一遍"""
        self.net.init = b'\0\0\0\x18ftypINIT' + os.urandom(100)
        for times in (1, 2):
            with self.subTest(times=times):
                cuts, self.said = [], 0

                def before(_q, name):
                    if name == 's24' and len(cuts) < 1 or name[0] == 's' and len(cuts) == 1 < times and self.said:
                        cuts.append(name)
                        self.net.mode = 'drop'

                def say(stage):
                    if stage == self.WAIT:
                        self.said += 1
                        self.net.mode = ''
                self.net.before = before
                with mock.patch.object(self, 'say', say):
                    self.complete(self.run_phone('hls'), 'hls')
                self.assertEqual(len(cuts), times)
                self.b._clear_dir(self.dir)

    def test_expired_segments_without_network(self):
        """换了出口 IP、分片全是 403，重新解析连着好几次没连上：等网络，不能清空换清晰度。
        列表还拿得到的也一样：列表给，不等于分片给"""
        from yt_dlp.networking.exceptions import TransportError
        for kind, free, fails in (('hls', False, 3), ('dash', False, 3), ('hls', True, 8), ('dash', True, 8)):
            with self.subTest(kind=kind, free=free):
                self.net.ip, self.net.before, self.net.free_list = 0, lambda q, name: name == 's20' and setattr(self.net, 'ip', 1), free
                calls = self.reparse(kind, [TransportError('Network is unreachable')] * fails)
                self.complete(self.run_phone(kind), kind)
                self.assertEqual(len(calls), fails + 1)
                self.b._clear_dir(self.dir)

    def test_empty_segments_for_a_while(self):
        """服务器有几秒给的分片全是空的：等一会儿接着下，不能当成这几片坏了"""
        def say(stage):
            if stage == self.WAIT:
                self.said += 1
                if self.said == 2:
                    self.net.empty = set()
        every = {f's{i}' for i in range(self.net.SEGS)}
        for kind in ('hls', 'dash'):
            with self.subTest(kind=kind), mock.patch.object(self, 'say', say):
                self.said, self.net.empty = 0, set()
                self.net.before = lambda q, name: name == 's20' and not self.said and setattr(self.net, 'empty', every)
                self.complete(self.run_phone(kind), kind)
                self.assertGreaterEqual(self.said, 2)
                self.b._clear_dir(self.dir)

    def test_clip_of_expired_segments(self):
        """只下一段（DASH）时地址过期：重新解析以后能接着下完"""
        calls = self.reparse('dash')
        self.net.ip = 1
        self.b._infos['off'] = ({'id': 'v', 'title': 'v', 'webpage_url': 'http://x/v', 'duration': 240, 'formats': self.net.formats('dash')},
                                [core.QualityOption('1080p', '1080p', 'hi', 'video', res=1080, streams=[('hi', 1)])])
        self.addCleanup(self.b._infos.pop, 'off', None)
        cb = types.SimpleNamespace(on_progress=lambda *a: None, on_retry=lambda *a: None, is_cancelled=lambda: False)
        r = json.loads(self.b.clip_prepare('off', 0, 10, 130, self.dir, cb))
        self.assertEqual((r.get('error'), len(calls)), (None, 1))

    def test_network_lost_before_the_first_segment(self):
        """刚拿到 m3u8 就断网，一片都还没下成：等网络好了接着下，不换清晰度"""
        self.net.before = lambda q, name: name[0] == 's' and not self.said and setattr(self.net, 'mode', 'drop')
        self.back_after = 2
        self.complete(self.run_phone('hls'), 'hls')

    def test_playlist_fails_once(self):
        self.net.mode, self.back_after = 'drop', 1
        self.complete(self.run_phone('hls'), 'hls')

    def test_missing_segments_are_still_told_after_pause(self):
        """跳过了一片以后暂停过（流量保护会自动暂停），下完还是要告诉用户缺了多少"""
        self.net.gone, pause = {'s12'}, []
        self.net.before = lambda q, name: pause.append(1) if name == 's40' else None
        self.stop = lambda: bool(pause)
        r = self.run_phone('hls')
        self.assertTrue(r.get('cancelled'), r)
        self.stop = lambda: False
        r = self.again()
        self.assertEqual((r.get('tag'), r.get('note')), ('1080p', '服务器上缺了 1 小段视频（约 4 秒），已跳过'), r)
        self.assertFalse(self.b._halfway)
