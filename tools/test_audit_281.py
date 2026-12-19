"""2.8.1 的代码审计（2026-12-13）找到的毛病，每条一个用例：只用编出来的数据、假的请求，不联网、不碰真实账号。

运行：.venv\\Scripts\\python.exe -X utf8 tools\\test_audit_281.py
      … --memory     连着解析 300 个视频，手机版的内存里还留着多少（A2，9B-13）
      … --volume     一次往云盘队列加很多文件，一共写了多少条（9F-12）

名字里的 D1、C1 是审计报告的编号。审计用例已全部去掉已知失败标记，末尾的 KnownBugTest 只测试标记本身。
每条都从软件真的走的入口进去，而且两头都查：不该动的没动，该做的也照样做了（不然「干脆什么都不删、不传」也会算修好）。
引擎的那一条（G1）在 pan/internal/queue/audit_test.go。一共 16 条。"""
import contextlib
import errno
import gc
import io
import json
import os
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from testkit import BRIDGE, ROOT, known_bug, needs, sandbox

_TMP = sandbox()
from app import bili_lists, config, core, fastdl, gdrive, logsafe, secure_store, task_store  # noqa: E402

sys.path.insert(0, BRIDGE)
import android_bridge as bridge  # noqa: E402
import cloud_bridge as phone_cloud  # noqa: E402

bridge._core = core


# ---------------------------------------------------------------- 编出来的数据

def phone_card(video_id, height, size=0):
    """手机版解析一个视频的结果（只有一种清晰度）。size：简介有多少字"""
    info = {'extractor_key': 'demo', 'id': str(video_id), 'title': 't', 'description': 'a' * size,
            'formats': [{'url': 'https://example.invalid/demo', 'vcodec': 'avc1', 'acodec': 'mp4a', 'width': height * 16 // 9,
                         'height': height, 'format_id': str(height), 'ext': 'mp4', 'protocol': 'https'}]}
    return bridge._video_result(info, 'https://example.invalid/demo', None, core._Logger(), False)


def pc_task(folder):
    """电脑版的一个下载任务：「Ep」，清晰度「HD」"""
    opt = core.QualityOption('HD', 'HD', '137', 'video', streams=[('137', 8)])
    video = core.ParsedVideo('https://example.invalid/1', {}, 'Ep', 'demo', 1, 'demo', [opt])
    return core.DownloadTask(video, opt, str(folder))


def manager(on_update=lambda task: None):
    return core.DownloadManager(config.Settings, on_update, lambda *a: None)


class Case(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp(dir=_TMP))

    def put(self, name, data=b'demo'):
        p = self.d / name
        p.write_bytes(data)
        return p

    def swap(self, target, **new):
        """换掉 target 里的几个名字，测完自动换回来"""
        p = mock.patch.multiple(target, **new)
        p.start()
        self.addCleanup(p.stop)

    def own_store(self):
        """任务文件写到这条测试自己的文件夹里"""
        self.swap(task_store, PATH=str(self.d / 'tasks.json'))


# ---------------------------------------------------------------- 文件和数据是谁的

class OwnershipTest(Case):
    def test_render_directory_ownership(self):
        from app import danmaku
        for name in ('danmaku_tmp_family', 'danmaku_tmp_' + '1' * 32):
            folder = self.d / name
            folder.mkdir()
            (folder / 'family.txt').write_bytes(b'user')
            old = time.time() - 8 * 3600
            os.utime(folder, (old, old))
        work = Path(danmaku._work_dir(str(self.d / 'movie.mp4')))
        self.assertTrue(work.is_dir())
        self.assertEqual([p.read_bytes() for p in self.d.glob('*/family.txt')], [b'user', b'user'])

    def test_render_clean_only_own_files(self):
        from app import danmaku, ffmpeg_runner, gif
        src, ass = self.put('video.mp4'), self.put('title.ass')
        self.swap(danmaku, _has_cover=lambda *a: False, _encoder_args=lambda *a: [])
        self.swap(gif, _probe=lambda *a: (200, 200, 25, 1))

        def fake(cmd, cwd, *args, **kw):
            path = Path(kw.get('render_path') or Path(cwd) / cmd[-1])
            path.write_bytes(b'output')
            (Path(cwd) / 'other').write_bytes(b'user')
            if cancel and path.name != 'pal.png':
                raise InterruptedError

        self.swap(ffmpeg_runner, run_ffmpeg=fake)
        self.swap(gif, run_ffmpeg=fake)
        for cancel in (True, False):
            for kind in ('gif', 'mp4'):
                with self.subTest(cancel=cancel, kind=kind):
                    out = self.d / ('copy.' + kind)
                    before = set(self.d.iterdir())
                    with self.assertRaises(InterruptedError) if cancel else contextlib.nullcontext():
                        if kind == 'mp4':
                            danmaku.burn('ff', src, ass, out)
                        else:
                            gif.make('ff', src, out)
                    if not cancel:
                        self.assertEqual(out.read_bytes(), b'output')
                    else:
                        self.assertFalse(out.exists())
                    dirs = [p for p in self.d.iterdir() if p.is_dir() and p not in before]
                    self.assertEqual(len(dirs), 1)
                    self.assertEqual([(p.name, p.read_bytes()) for p in dirs[0].iterdir()], [('other', b'user')])

    def test_burned_only_own_subtitles(self):
        for staged in (True, False):
            with self.subTest(staged=staged):
                t = pc_task(self.d)
                base = str(self.d / ('stage' if staged else 'plain'))
                if staged:
                    base = os.path.splitext(t.files.temp(base + '.mp4'))[0]
                t.filepath = base + '.mp4'
                out = base + ' burned.mp4'
                for p in (t.filepath, base + '.danmaku.ass', base + '.zh.srt', out):
                    Path(p).write_bytes(b'mine')
                    t.files.finished(p)
                t.attachments = {base + '.zh.srt': 'subtitle', base + '.danmaku.ass': 'danmaku'}
                for ext in ('.en.srt', '.cc.vtt'):
                    Path(base + ext).write_bytes(b'user')
                manager()._keep_only_burned(t, base, out)
                self.assertEqual(Path(base + ' burned.zh.srt').read_bytes(), b'mine')
                self.assertFalse(Path(base + '.danmaku.ass').exists())
                self.assertFalse(Path(base + '.mp4').exists())
                self.assertEqual(Path(out).read_bytes(), b'mine')
                for ext in ('.en.srt', '.cc.vtt'):
                    self.assertTrue(Path(base + ext).exists())
                    self.assertEqual(Path(base + ext).read_bytes(), b'user')

    def test_cancel_silent_render(self):
        import subprocess
        from app import ffmpeg_runner
        for silent in ('', 'import os; os.close(1); '):
            # 第二种编码器已关掉进度管道，但进程仍然挂着。最晚三秒自行退出，旧实现也不会拖死测试。
            cmd = [sys.executable, '-c', 'import time; ' + silent + 'time.sleep(3)']
            with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                  creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as proc:
                begin = time.monotonic()
                try:
                    with self.assertRaises(InterruptedError):
                        ffmpeg_runner.read_render(proc, 1, None, lambda: time.monotonic() - begin > .25)
                    self.assertLess(time.monotonic() - begin, 2.5)
                    self.assertIsNotNone(proc.poll())
                    self.assertTrue(proc.stdout.closed and proc.stderr.closed)
                finally:
                    if proc.poll() is None:
                        proc.kill()

    def test_render_closes_pipes(self):
        from app import ffmpeg_runner
        for stop in (False, True):
            proc = SimpleNamespace(stdout=io.StringIO('out_time_us=1\n'), stderr=io.StringIO(''),
                                   returncode=0, wait=lambda: None, kill=lambda: None)
            with contextlib.suppress(InterruptedError):
                ffmpeg_runner.read_render(proc, 1, None, lambda: stop)
            self.assertTrue(proc.stdout.closed and proc.stderr.closed)

    def test_render_interrupted_by_replacement(self):
        from app import danmaku, ffmpeg_runner
        src, ass = self.put('src.mp4'), self.put('input.ass')
        self.swap(danmaku, _has_cover=lambda *a: False, _encoder_args=lambda *a: [])
        out = self.d / 'copy.mp4'
        work = []

        def fake(cmd, cwd, *args, **kw):
            work.append(Path(cwd))
            Path(kw['render_path']).write_bytes(b'output')
            out.write_bytes(b'user')
            other = self.put('incoming', b'other')
            os.replace(other, Path(cwd) / 'dm.ass')

        self.swap(ffmpeg_runner, run_ffmpeg=fake)
        with contextlib.suppress(OSError):
            danmaku.burn('ff', src, ass, out)
        self.assertEqual(out.read_bytes(), b'user')
        self.assertEqual((work[0] / 'dm.ass').read_bytes(), b'other')
        self.assertFalse((work[0] / 'out.mp4').exists())

    def test_render_target_before_work_dir(self):
        """目标检查后、建立转码目录前，同名文件到场或替换掉原件，都不能接管。"""
        from app import danmaku, ffmpeg_runner, gif
        from app.core import manager as queue

        def encode(cmd, cwd, *args, **kw):
            Path(kw.get('render_path') or Path(cwd) / cmd[-1]).write_bytes(b'rendered')

        def source(data):
            t = pc_task(self.d)
            t.filepath = t.files.temp(str(self.d / 'same.mp4'))
            Path(t.filepath).write_bytes(data)
            t.files.finished(t.filepath)
            return t

        self.put('ffmpeg.exe', b'')
        self.swap(queue, ffmpeg_dir=lambda: str(self.d))
        self.swap(danmaku, _has_cover=lambda *a: False, _encoder_args=lambda *a: [])
        self.swap(ffmpeg_runner, run_ffmpeg=encode)
        self.swap(gif, run_ffmpeg=encode)
        other = source(b'other')
        for kind, suffix in (('gif', '.gif'), ('burn', core.BURNED_MARK + '.mp4')):
            neighbor = Path(other.filepath).with_name('same' + suffix)
            neighbor.write_bytes(b'other output')
            other.files.finished(str(neighbor))
            for mode in ('new', 'own', 'arrival', 'replacement'):
                with self.subTest(kind=kind, mode=mode):
                    t = source(b'original')
                    t.overwrite = True
                    src = Path(t.filepath)
                    base = os.path.splitext(t.filepath)[0]
                    out = Path(base + suffix)
                    if mode in ('own', 'replacement'):
                        out.write_bytes(b'previous')
                        t.files.finished(str(out))
                    conflict = mode in ('arrival', 'replacement')

                    def arrive(*a):
                        if conflict:
                            os.replace(self.put('incoming', b'foreign'), out)
                        return 200, 200, 25, 1

                    if kind == 'gif':
                        with mock.patch.object(gif, '_probe', arrive):
                            with self.assertRaises(OSError) if conflict else contextlib.nullcontext():
                                manager()._make_gif(t)
                    else:
                        ass = base + '.danmaku.ass'
                        Path(ass).write_bytes(b'subtitle')
                        t.files.finished(ass)
                        manager(arrive)._burn_danmaku(t, base, config.Settings(keep_original=True))
                        self.assertEqual(bool(t.burned_path), not conflict)
                        self.assertEqual(Path(ass).read_bytes(), b'subtitle')
                    self.assertEqual(out.read_bytes(), b'foreign' if conflict else b'rendered')
                    if conflict or kind == 'burn':
                        self.assertEqual(src.read_bytes(), b'original')
                    self.assertEqual(Path(other.filepath).read_bytes(), b'other')
                    self.assertEqual(neighbor.read_bytes(), b'other output')

    @needs('PySide6')
    def test_batch_remove_acknowledgement(self):
        from app.pan_ui import PanMixin
        for delete in (None, False, True):
            with self.subTest(delete=delete):
                calls, dropped, events, changes = [], [], [], []
                def send(method, args=None, callback=None):
                    if method == 'removeMany':
                        calls.append((args, callback))

                class Win(PanMixin):
                    pan = SimpleNamespace(call=send, alive=True, tasks_loaded=True)
                    history = SimpleNamespace(update_batch=lambda i, **kw: changes.append((i, kw['state'])))
                    _cloud_flags = {}
                    _pan_add_view = lambda self, b: None
                    _pan_refresh_views = lambda self: None
                    _pan_drop_views = lambda self, i: dropped.append(i)
                    notify = lambda self, text, *a: events.append(text)

                w = Win()
                b = SimpleNamespace(id=1, title='batch', task_ids=['one'], state='active', record_id=0,
                                    stats=lambda pan: dict(total=0), removing=False, remove_failed=False, tasks=lambda pan: [])
                w.pan_batches = {1: b, 2: SimpleNamespace(id=2, state='done', removing=False, remove_failed=False)}
                remove = lambda: w.pan_clear_batch(b) if delete is None else w.pan_delete_batch(b, delete)
                remove()
                self.assertIn(1, w.pan_batches)
                remove()
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][0], dict(ids=['one'], deleteFile=bool(delete)))
                w._pan_check_batches()  # 删除通知可能比回复先到
                self.assertFalse(dropped or changes)
                calls[0][1](None, 'busy')
                self.assertTrue(events)
                self.assertIn(1, w.pan_batches)
                self.assertFalse(dropped or changes)
                remove()
                events.clear()
                calls[1][1]({'kept': 2, 'failed': 2, 'deleted': 3, 'missing': 1,
                             'items': [{'status': 'kept', 'reason': 'requested'}, {'status': 'kept', 'reason': 'changed'}]}, '')
                self.assertEqual(len(events), 1)
                self.assertIn('保留 1', events[0])
                self.assertIn('未能删除 2', events[0])
                self.assertEqual(dropped, [1])
                self.assertEqual(changes, [(1, 'cleared')])
                self.assertEqual(list(w.pan_batches), [2])

    def test_D1_cancel(self):
        """取消一个任务：它自己的临时文件删干净，名字开头一样的别的任务、已经下好的成品都留着"""
        t = pc_task(self.d)
        t._expected_name = str(self.d / 'Ep [HD].mp4')
        t.status = core.PAUSED
        keep = sorted(['Ep [HD] 2.mp4.part', 'Ep [HD].final.mp4', 'Ep [HD] 2.mp4.part.vdstate'])
        own = ['Ep [HD].mp4.part', 'Ep [HD].mp4.part-Frag3', 'Ep [HD].mp4.ytdl', 'Ep [HD].temp.mp4',
               'Ep [HD].f137.mp4', 'Ep [HD].f137.mp4.part', 'Ep [HD].f137.mp4.part.vdstate']
        for name in keep:
            self.put(name, b'other')
        folder = self.d
        if hasattr(t, 'files'):
            folder = Path(t.files.temp(t._expected_name)).parent
            t.files.stream(str(folder / 'Ep [HD].f137.mp4'))
        for name in own:
            (folder / name).write_bytes(b'partial')
        if hasattr(t, 'files'):
            t.files.collect()
        manager().cancel(t)
        self.assertEqual(sorted(p.name for p in self.d.iterdir()), keep)
        for name in keep:
            self.assertEqual((self.d / name).read_bytes(), b'other')

    def test_cancel_without_proof_or_replaced(self):
        t = pc_task(self.d)
        t.status = core.PAUSED
        t._expected_name = str(self.d / 'Ep.1.mp4')
        outside = [self.put(n) for n in ('Ep.1.mp4.part', 'Ep.10.mp4.part', 'Ep.1.f137.mp4', 'Ep.1 [SD].mp4.part')]
        if hasattr(t, 'files'):
            p = Path(t.files.temp(t._expected_name) + '.part')
            p.write_bytes(b'old')
            t.files.collect()
            p.write_bytes(b'demo')
            outside += [p, self.put(p.parent / 'personal.txt')]
        manager().cancel(t)
        self.assertTrue(all(p.exists() and p.read_bytes() == b'demo' for p in outside))

    def test_busy_and_reparsed(self):
        t = pc_task(self.d)
        t.status = core.PAUSED
        old = str(self.d / 'Ep.mp4')
        t._expected_name = str(self.d / 'Ep.2.mp4')
        other = self.put('Ep.final.mp4.part')
        if hasattr(t, 'files'):
            p = Path(t.files.temp(old) + '.part')
            p.write_bytes(b'own')
            t.files.collect()
            with mock.patch('os.remove', side_effect=PermissionError):
                manager()._drop_old_partials(t, old)
            self.assertTrue(p.exists())
            manager()._drop_old_partials(t, old)
            self.assertFalse(p.exists())
        else:
            manager()._drop_old_partials(t, old)
        self.assertTrue(other.exists() and other.read_bytes() == b'demo')

    def test_D2_resume_identity(self):
        """接着下的时候，服务器上已经换成了另一份一样长的内容：不能把两份拼在一起"""
        p = self.put('demo.part', b'AAAA....')
        state = self.d / 'demo.part.vdstate'
        state.write_text(json.dumps({'total': 8, 'segments': [[0, 8, 4]]}))
        body = b'BBBBBBBB'

        def serve(url, headers):
            a, b = headers['Range'].split('=')[1].split('-')
            a, b = int(a), int(b or len(body) - 1)
            r = io.BytesIO(body[a:b + 1])
            r.status = 206
            r.headers = {'Content-Range': f'bytes {a}-{b}/8', 'Content-Type': 'video/mp4', 'Content-Length': str(b + 1 - a), 'ETag': '"new"'}
            return r

        dl = fastdl.FastDownloader(['https://example.invalid/new'], {}, str(p), serve, connections=1, state_path=str(state))
        dl.run()
        self.assertEqual(p.read_bytes(), body, f'done={dl.done} fetched={dl.fetched}')
        self.assertEqual([x.read_bytes() for x in self.d.glob('demo.part.old-*')], [b'AAAA....'])

    def test_resource_includes_video_and_stream(self):
        part = self.put('vid.part', b'orig....')
        state = str(part) + '.vdstate'
        for source in (('site', 'other', '137'), ('site', 'video', '140')):
            part.write_bytes(b'orig....')
            old = fastdl.FastDownloader(['https://example.invalid/1'], {}, str(part), None, state_path=state,
                                        resource=('site', 'video', '137'))
            old.total, old.etag, old._segs = 8, '"1"', [fastdl._Seg(0, 8, 4)]
            old._save_state(True)
            # 旧前缀和资源标记都一样时，也不能跨作品或跨音轨接着写。
            def same_prefix(*_):
                r = io.BytesIO(b'orig')
                r.status = 206
                r.headers = {'Content-Range': 'bytes 0-3/8'}
                return r
            new = fastdl.FastDownloader(['https://example.invalid/1'], {}, str(part), same_prefix, state_path=state,
                                        resource=source)
            new.total, new.etag = old.total, old.etag
            self.assertIsNone(new._load_state())
            self.assertEqual(part.read_bytes(), b'orig....')

    def test_same_length_changed_or_unsigned(self):
        before = b'ABCD' * 1000
        other = self.put('neighbor.part', b'other')
        for n, (old, updated, old_tag, new_tag) in enumerate([
                (None, b'Z' * 4000, '', ''), ('legacy', b'Z' * 4000, '', ''),
                ('current', before, '"one"', '"one"'), ('current', before, '', ''),
                ('current', b'Z' * 4000, '"one"', '"two"'),
                ('current', before[:3000] + b'Z' * 1000, '"one"', '"two"'),
                ('current', before[:400] + b'X' * 100 + before[500:3000] + b'Z' * 1000, '', ''),
                ('current', before[:1900] + b'Z' * 2100, '', '')]):
            with self.subTest(n=n):
                part = self.put(str(n) + '.part', before[:2000] if old is None else before[:2000] + bytes(2000))
                state = Path(str(part) + '.vdstate')
                calls = []

                def serve(url, headers):
                    a, b = map(int, headers['Range'].split('=')[1].split('-'))
                    calls.append((a, b))
                    r = io.BytesIO(updated[a:b + 1])
                    r.status = 206
                    r.headers = {'Content-Range': f'bytes {a}-{b}/4000', 'ETag': new_tag}
                    return r

                def downloader(token):
                    return fastdl.FastDownloader(['https://example.invalid/video?sig=' + token], {}, str(part),
                                                 serve, connections=1, state_path=str(state), adopt_partial=True,
                                                 resource=('site', '1', '2'))
                if old == 'legacy':
                    state.write_text(json.dumps({'total': 4000, 'segments': [[0, 4000, 2000]]}))
                elif old == 'current':
                    first = downloader('secret')
                    first.total, first.etag, first._segs = 4000, old_tag, [fastdl._Seg(0, 4000, 2000)]
                    first._save_state(True)
                    self.assertNotIn('secret', state.read_text())
                    self.assertIn('version', json.loads(state.read_text()))
                previous = part.read_bytes()
                dl = downloader('renewed')
                dl.run()
                self.assertEqual(part.read_bytes(), updated)
                self.assertEqual(other.read_bytes(), b'other')
                if updated == before:
                    self.assertEqual(dl.fetched, 2000)
                    transferred = sum(b - a + 1 for a, b in calls)
                    if old_tag:
                        self.assertLess(transferred, 4000)
                    else:
                        self.assertGreaterEqual(transferred, 4001)  # 另有探测和网页识别
                        self.assertIn((0, 1999), calls)
                else:
                    self.assertEqual(dl.fetched, 4000)
                    self.assertEqual([x.read_bytes() for x in self.d.glob(part.name + '.old-*')], [previous])

    @needs('PySide6')
    def test_C1_gallery(self):
        """图文帖三张里选了两张：云盘只收到这两张，同一个文件夹里没选的图、用户自己放的文件都不传。
        （只选一张的，任务记的就是那张图自己，不会多传）"""
        from app.cloud_ui import CloudMixin

        def fetch(ydl, urls, headers, path, on_bytes, stopped):
            Path(path).write_bytes(b'demo')
            on_bytes(4)
            return 4, path

        self.swap(core, fetch_file=fetch)
        info = {'extractor_key': 'demo', 'id': '1', 'title': 'demo',
                'vd_gallery': [{'url': f'https://example.invalid/{i}.jpg', 'ext': 'jpg'} for i in (1, 2, 3)]}
        option = core.gallery_options(info)[0]
        t = core.DownloadTask(core.ParsedVideo('https://example.invalid/1', info, 'demo', 'demo', 0, 'demo', [option]), option, str(self.d))
        t.pick = (1, 3)
        manager()._download(t)
        self.assertEqual((t.status, sorted(os.listdir(t.filepath))), (core.DONE, ['demo_01.jpg', 'demo_03.jpg']), t.error)
        for name in ('demo_02.jpg', 'personal.txt'):        # 以前下过的另一张、用户自己放进去的
            (Path(t.filepath) / name).write_bytes(b'other')
        queued = []

        class Win(CloudMixin):
            cloud_ready, settings, _cloud_announced = True, SimpleNamespace(cloud_keep_local=False), set()
            cloud = SimpleNamespace(add_many=lambda items, *a, **kw: [queued.append(Path(p).name) for p, _, _stamp in items])
            task_views, task_lines = {}, {}

        Win().cloud_upload_task(t)
        self.assertEqual(sorted(queued), ['demo_01.jpg', 'demo_03.jpg'])

    @needs('PySide6')
    def test_gallery_history_and_batch(self):
        from app.cloud_ui import CloudMixin
        from app.history import History

        def fetch(ydl, urls, headers, path, on_bytes, stopped):
            if path.endswith('_03.jpg'):
                path = path[:-3] + 'webp'
            Path(path).write_bytes(b'demo')
            on_bytes(4)
            return 4, path

        self.swap(core, fetch_file=fetch)
        info = {'extractor_key': 'demo', 'id': '1', 'title': 'demo',
                'vd_gallery': [{'url': f'https://example.invalid/{i}.jpg'} for i in range(10)]}
        info['vd_gallery'][2]['live'] = {'url': 'https://example.invalid/live.mp4'}
        option = core.gallery_options(info)[0]
        v = core.ParsedVideo('https://example.invalid/1', info, 'demo', 'demo', 0, 'demo', [option])
        history = History(str(self.d / 'history.db'))
        self.addCleanup(history.conn.close)
        sent = []

        class Win(CloudMixin):
            cloud_ready, settings, _cloud_announced = True, SimpleNamespace(cloud_keep_local=False), set()
            cloud = SimpleNamespace(add_many=lambda items, *a, **kw: [sent.append(Path(p).name) for p, _, _stamp in items])
            task_views, task_lines = {}, {}
            notify = _cloud_refresh_rec = lambda *a: None

        win = Win()
        win.history = history
        folder = self.d / 'demo'
        folder.mkdir()
        doc = self.put('demo/private.txt', b'personal')
        for pick, names in [((1, 9), ['demo_01.jpg', 'demo_09.jpg']),
                            ((3, 8), ['demo_03.webp', 'demo_03.mp4', 'demo_08.jpg'])]:
            t = core.DownloadTask(v, option, str(self.d))
            t.pick = pick
            m = manager()
            m.get_settings = lambda: config.Settings(filename_template='title')
            m._download(t)
            self.assertEqual(t.status, core.DONE, t.error)
            self.assertEqual(Path(t.filepath), folder)
            rec = dict(id=history.add(t), filepath=t.filepath, platform='demo', ts=time.time())
            win.cloud_upload_record(rec)
            self.assertCountEqual(sent, names)
            sent.clear()
        self.assertEqual([(f['index'], f['ext']) for f in t.outputs], [(3, 'webp'), (3, 'mp4'), (8, 'jpg')])
        win.cloud_upload_record(dict(rec, id=99999))
        self.assertFalse(sent)
        picked = folder / 'demo_01.jpg'
        st = picked.stat()
        volume = st.st_dev & 0xffffffff if os.name == 'nt' else st.st_dev   # Go 的 Windows 卷序列号为 32 位
        item = dict(relative=picked.name, id=f'{volume:x}:{st.st_ino:x}', size=st.st_size, modified=st.st_mtime_ns)
        task = dict(filePath=str(folder), outputs=[item], status='completed')
        win.pan = None
        batch = SimpleNamespace(tasks=lambda e: [task], done_paths=lambda e: [str(folder)], id=1, title='test',
                                save_dir=str(self.d), provider_name='test', ts=time.time())
        win.cloud_upload_batch(batch)
        self.assertEqual(sent, [picked.name])
        picked.write_bytes(b'changed')
        win.cloud_upload_batch(batch)
        task.pop('outputs')
        win.cloud_upload_batch(batch)
        self.assertEqual(sent, [picked.name])
        other = self.put('Ep.zh.srt', b'other task')
        video = pc_task(self.d)
        video.filepath = str(self.put('Ep.mp4'))
        manager()._finish(video)
        win.cloud_upload_task(video)
        self.assertEqual(sent, [picked.name, 'Ep.mp4'])
        self.assertEqual(other.read_bytes(), b'other task')
        self.assertEqual(doc.read_bytes(), b'personal')
        self.assertEqual((folder / 'demo_09.jpg').read_bytes(), b'demo')

    @needs('PySide6')
    def test_gallery_after_replacement(self):
        from app.cloud_ui import CloudMixin
        self.own_store()
        self.own_queue()

        def fetch(ydl, urls, headers, path, on_bytes, stopped):
            Path(path).write_bytes(b'original')
            on_bytes(8)
            return 8, path

        self.swap(core, fetch_file=fetch)
        info = {'id': '1', 'title': 'demo', 'vd_gallery': [{'url': 'url'}] * 4}
        opt = core.gallery_options(info)[0]
        v = core.ParsedVideo('https://example.invalid/1', info, 'demo', 'demo', 0, 'demo', [opt])
        t = core.DownloadTask(v, opt, str(self.d))
        t.pick = (1, 2, 3)
        m = manager()
        m._download(t)
        first, second, third = (Path(f['path']) for f in t.outputs)
        t.status = core.PAUSED
        third.unlink()
        task_store.save([t])
        first.write_bytes(b'personal')
        again, = task_store.load()
        m._download(again)
        self.assertEqual(again.status, core.DONE)
        received, recycled = [], []
        self.swap(gdrive, to_recycle_bin=recycled.append)
        up = gdrive.Uploader(self.drive(lambda p: received.append(p) or 'ok'), workers=0)
        class Win(CloudMixin):
            cloud_ready, settings, _cloud_announced = True, SimpleNamespace(cloud_keep_local=False), set()
            task_views, task_lines = {}, {}

        w = Win()
        w.cloud = up
        add = up.add_many

        def swapped(items, *a, **kw):
            checked = list(items)
            second.write_bytes(b'replaced')
            return add(checked, *a, **kw)
        self.swap(up, add_many=swapped)
        w.cloud_upload_task(again)
        self.drain(up)
        self.assertEqual(received, [str(third)])
        self.assertEqual(recycled, [str(third)])
        self.assertEqual(first.read_bytes(), b'personal')
        self.assertEqual(second.read_bytes(), b'replaced')

    def own_queue(self):
        """上传队列、「已上传」的记录写到这条测试自己的文件夹里"""
        self.swap(gdrive, QUEUE_PATH=str(self.d / 'jobs.json'), UPLOADED_PATH=str(self.d / 'done.json'))

    def drive(self, upload):
        """假的云盘：upload(本地路径) 是「传上去了」，返回云盘上的编号"""
        return SimpleNamespace(auth=SimpleNamespace(email='A', logged_in=True), ensure_folder=lambda f: 'folder',
                               find_same=lambda *a, **k: None, start_upload=lambda *a: 'session',
                               upload=lambda path, *a, **k: upload(path))

    def drain(self, up):
        """后台上传的那个线程干的活，在这里从头干到没有可传的为止"""
        class Idle(Exception):
            pass
        with mock.patch.object(up._cv, 'wait', side_effect=Idle), contextlib.suppress(Idle):
            up._worker()
        up.flush()

    def phone_queue(self, receive):
        self.own_queue()
        drive = self.drive(receive)
        up = gdrive.Uploader(drive, workers=0)
        self.swap(phone_cloud, _drive=drive, _uploader=up)
        self.addCleanup(up.flush)
        return up

    def metered_queue(self, receive):
        self.own_queue()
        network = SimpleNamespace(paused=True)
        network.blocked = lambda: network.paused
        drive = self.drive(receive)
        self.swap(phone_cloud, _drive=None, _uploader=None)
        gate = mock.patch.object(phone_cloud, '_network', network, create=True)
        gate.start()
        self.addCleanup(gate.stop)
        uploader = gdrive.Uploader
        with mock.patch.object(gdrive, 'available', return_value=True), mock.patch.object(gdrive, 'Drive', return_value=drive), \
                mock.patch.object(gdrive, 'Uploader', lambda d, **kw: uploader(d, workers=0, **kw)):
            phone_cloud._activate()
        self.addCleanup(phone_cloud._uploader.flush)
        return phone_cloud._uploader, network

    def test_phone_metered_restart(self):
        sent, trash, requests = [], [], []
        a, b = self.put('mine.mp4'), self.put('neighbor', b'other')
        self.own_queue()
        self.swap(gdrive, to_recycle_bin=trash.append)
        before = gdrive.Uploader(self.drive(None), workers=0)
        before.add(str(a), ['folder'], keep_local=False)
        before.flush()
        up, net = self.metered_queue(lambda p: sent.append(p) or 'ok')
        up.drive.ensure_folder = lambda folder: requests.append(folder) or 'folder'
        self.drain(up)
        self.assertEqual((requests, sent, trash, up.pending()), ([], [], [], 1))
        net.paused = False
        self.drain(up)
        self.assertEqual((sent, trash, up.pending()), ([str(a)], [str(a)], 0))
        self.assertEqual((a.read_bytes(), b.read_bytes()), (b'demo', b'other'))

    def test_phone_metered_in_flight(self):
        up, net = self.metered_queue(None)
        a, b = self.put('movie.mp4'), self.put('other-task', b'untouched')
        sent, sessions, trash = [], [], []
        self.swap(gdrive, to_recycle_bin=trash.append)

        def send(path, session, progress, cancelled):
            sessions.append(session)
            if len(sessions) == 1:
                progress(1, 4)
                net.paused = True
                if cancelled():
                    raise InterruptedError
            sent.append(path)
            return 'ok'
        up.drive.upload = send
        net.paused = False
        up.add(str(a), ['folder'], keep_local=False)
        self.drain(up)
        self.assertEqual((sent, trash, up.pending()), ([], [], 1))
        net.paused = False
        self.drain(up)
        self.assertEqual(sessions, ['session', 'session'])
        self.assertEqual((sent, trash), ([str(a)], [str(a)]))
        self.assertEqual((a.read_bytes(), b.read_bytes()), (b'demo', b'untouched'))

    def test_phone_metered_inside_chunk(self):
        a = self.put('movie.mp4')
        stream, pause = [], []

        def put(url, data, **kw):
            stream.append(data.read(1))
            pause.append(True)
            stream.append(data.read())
            return SimpleNamespace(status_code=200, json=lambda: {'id': 'ok'})

        drive = SimpleNamespace(session=lambda: SimpleNamespace(put=put), _uploaded_bytes=lambda *a: 0)
        with self.assertRaises(InterruptedError):
            gdrive.Drive.upload(drive, str(a), 'session', cancelled=lambda: bool(pause))
        self.assertEqual(stream, [b'd'])
        self.assertEqual(a.read_bytes(), b'demo')

    def test_phone_replaced_before_queue(self):
        sent, trash = [], []
        up = self.phone_queue(lambda p: sent.append(p) or 'id')
        self.swap(gdrive, to_recycle_bin=trash.append)
        a, b = self.put('photo.jpg', b'mine'), self.put('b.jpg', b'neighbor')
        identity = gdrive._identity(a)
        a.write_bytes(b'user')
        os.utime(a, ns=(identity[3], identity[3]))
        paths = json.dumps([dict(path=str(a), identity=identity)])
        phone_cloud.add_video(paths, 'demo', 1, 't', 'g', False, gdrive.account_key(up.drive.auth))
        self.drain(up)
        self.assertEqual((sent, trash), ([], []))
        self.assertEqual((a.read_bytes(), b.read_bytes()), (b'user', b'neighbor'))

    def test_phone_large_file_changed_outside_samples(self):
        sent, trash = [], []
        up = self.phone_queue(lambda p: sent.append(p) or 'id')
        self.swap(gdrive, to_recycle_bin=trash.append)
        a = self.put('big.mp4', b'A' * (1 << 20))
        neighbor = self.put('other-task', b'other')
        saved = bridge.output_identity(str(a))
        stamp = a.stat().st_mtime_ns
        with a.open('r+b') as f:
            f.seek(100000)
            f.write(b'personal')
        os.utime(a, ns=(stamp, stamp))
        changed = a.read_bytes()
        paths = json.dumps([dict(path=str(a), identity=saved)])
        phone_cloud.add_video(paths, 'demo', 1, 't', 'g', False, gdrive.account_key(up.drive.auth))
        self.drain(up)
        self.assertEqual((sent, trash), ([], []))
        self.assertFalse(phone_cloud.uploaded(str(a)))
        self.assertEqual((a.read_bytes(), neighbor.read_bytes()), (changed, b'other'))
        # 同一批里另一份完整的大视频重启后仍能上传。
        good = self.put('original.mp4', b'B' * (1 << 20))
        paths = json.dumps([dict(path=str(good), identity=bridge.output_identity(str(good)))])
        phone_cloud.add_video(paths, 'demo', 1, 't', 'g', True, gdrive.account_key(up.drive.auth))
        up.flush()
        self.drain(gdrive.Uploader(up.drive, workers=0))
        self.assertEqual((sent, trash), ([str(good)], []))
        self.assertEqual((a.read_bytes(), neighbor.read_bytes()), (changed, b'other'))

    def test_phone_replaced_during_upload(self):
        trash = []
        a, b = self.put('phone.jpg'), self.put('other.jpg', b'other')
        def upload(p):
            a.write_bytes(b'user replacement')
            return 'remote'
        up = self.phone_queue(upload)
        self.swap(gdrive, to_recycle_bin=trash.append)
        paths = json.dumps([dict(path=str(a), identity=gdrive._identity(a))])
        self.assertEqual(phone_cloud.add_video(paths, 'demo', 1, 't', 'g', False, gdrive.account_key(up.drive.auth)), 1)
        self.drain(up)
        self.assertFalse(phone_cloud.uploaded(str(a)))
        self.assertFalse(trash)
        self.assertEqual((a.read_bytes(), b.read_bytes()), (b'user replacement', b'other'))

    def test_phone_many_only_one_write(self):
        sent = []
        up = self.phone_queue(lambda p: sent.append(p) or 'id')
        files = [self.put(f'{i}.bin') for i in range(40)]
        other = self.put('ignore.bin')
        paths = [dict(path=str(p), identity=gdrive._identity(p)) for p in files]
        with mock.patch.object(up, '_persist', wraps=up._persist) as writes:
            n = phone_cloud.add_video(json.dumps(paths * 2), 'demo', 1, 'many', 'g', True, gdrive.account_key(up.drive.auth))
            up.flush()
            self.assertEqual((n, writes.call_count), (40, 1))
        self.drain(up)
        self.assertCountEqual(sent, [str(p) for p in files])
        self.assertEqual(other.read_bytes(), b'demo')

    def test_phone_one_scan_per_summary(self):
        up = self.phone_queue(lambda p: 'id')
        class Count(dict):
            scans = 0
            def values(self):
                self.scans += 1
                return super().values()
        up.jobs = Count({i: dict(group=str(i), account=gdrive.account_key(up.drive.auth), state='queued',
                                 title='g', size=10, done=3, error='') for i in range(100)})
        data = json.loads(phone_cloud.summary())
        self.assertEqual((data['pending'], len(data['groups']), data['groups']['2']['done']), (100, 100, 3))
        self.assertEqual(up.jobs.scans, 1)

    def test_phone_account_at_enqueue(self):
        received, recycled = [], []
        up = self.phone_queue(lambda p: received.append(Path(p).name) or 'id')
        self.swap(gdrive, to_recycle_bin=recycled.append)
        f, other = self.put('private.png'), self.put('other.txt', b'unrelated')
        owner = gdrive.account_key(up.drive.auth)
        data = json.dumps([dict(path=str(f), identity=gdrive._identity(f))])
        def enqueue():
            args = [str(f) if hasattr(phone_cloud, '_sidecars') else data, 'site', 1, 'A record', 'rec:11', False]
            if 'account' in json.loads(phone_cloud.state()):
                args.append(owner)
            return phone_cloud.add_video(*args)
        up.drive.auth.email = 'B'
        enqueue()
        self.drain(up)
        self.assertEqual(received, [])
        self.assertFalse(recycled)
        self.assertEqual(list(up.jobs.values())[0]['account'], owner)
        up.flush()
        up.drive.auth.email = 'B'
        up = gdrive.Uploader(up.drive, workers=0)
        self.swap(phone_cloud, _uploader=up)
        self.drain(up)
        self.assertEqual(json.loads(phone_cloud.summary())['groups'], {})
        up.drive.auth.logged_in = False
        self.assertFalse(up.pending())
        up.drive.auth.email, up.drive.auth.logged_in = 'A', True
        self.drain(up)
        self.assertEqual(received, ['private.png'])
        self.assertEqual(recycled, [str(f)])
        up.drive.auth.email = 'B'
        self.assertFalse(phone_cloud.uploaded(str(f)))
        self.assertEqual((other.read_bytes(), f.read_bytes()), (b'unrelated', b'demo'))

    @needs('PySide6')
    def test_cloud_changed_record_notice(self):
        from app.cloud_ui import CloudMixin
        messages, sent = [], []
        up = self.phone_queue(lambda p: sent.append(p) or 'id')
        video, neighbor = self.put('v.mp4'), self.put('v.srt', b'user')
        outputs = [dict(path=str(video), stamp=gdrive._stamp(video))]

        class Win(CloudMixin):
            cloud_ready, cloud, settings, _cloud_announced = True, up, SimpleNamespace(cloud_keep_local=True), set()
            history = SimpleNamespace(details=lambda ids: {1: dict(outputs=outputs)})
            notify = lambda self, text, *args: messages.append(text)
            _cloud_refresh_rec = lambda *args: None

        record = dict(id=1, title='v', platform='demo', filepath=str(video), ts=1)
        video.write_bytes(b'replacement')
        Win().cloud_upload_record(record)
        self.drain(up)
        self.assertEqual((sent, video.read_bytes(), neighbor.read_bytes()), ([], b'replacement', b'user'))
        self.assertIn('未上传', messages[-1])
        self.assertNotIn('已在云盘', messages[-1])
        outputs[0]['stamp'] = gdrive._stamp(video)
        Win().cloud_upload_record(record)
        self.assertIn('开始上传', messages[-1])
        self.drain(up)
        self.assertEqual(sent, [str(video)])

    def test_cloud_partial_outputs(self):
        sent, recycled = [], []
        up = self.phone_queue(lambda p: sent.append(p) or 'id')
        self.swap(gdrive, to_recycle_bin=recycled.append)
        video, cover, other = self.put('v.mp4'), self.put('v.jpg'), self.put('v.mp4.part', b'other')
        rows = [dict(path=str(p), identity=gdrive._identity(p)) for p in (video, cover)]
        video.write_bytes(b'replacement')
        owner = gdrive.account_key(up.drive.auth)
        self.assertEqual(phone_cloud.add_video(json.dumps(rows), 'demo', 1, 'v', 'g', False, owner), 1)
        up.flush()
        # 队列重开也不能把只有封面的上传报成全部成功。
        resumed = gdrive.Uploader(up.drive, workers=0)
        self.swap(phone_cloud, _uploader=resumed)
        self.drain(resumed)
        self.assertEqual((sent, recycled), ([str(cover)], [str(cover)]))
        self.assertEqual((video.read_bytes(), other.read_bytes()), (b'replacement', b'other'))
        group = json.loads(phone_cloud.summary())['groups']['g']
        self.assertEqual((group['state'], group['ndone'], group['n']), ('partial', 1, 2))
        self.assertFalse(phone_cloud.uploaded(str(video)))

    def test_phone_backup_checkpoint(self):
        sent = []
        up = self.phone_queue(lambda p: sent.append(p) or 'id')
        owner = gdrive.account_key(up.drive.auth)
        a = self.put('a')
        rows = json.dumps([dict(filePath=str(a), status='completed')])
        args = (rows, 'demo', 1, str(self.d), 'batch', 'b', True, owner, True)
        with mock.patch.object(gdrive, '_save_queue', side_effect=OSError('full')):
            reply = json.loads(phone_cloud.add_files(*args))
            up.flush()
            self.assertIs(reply.get('confirmed'), False)
        reply = json.loads(phone_cloud.add_files(*args))
        self.assertIs(reply.get('confirmed'), True)
        self.assertEqual(reply['added'], 0)
        restored = gdrive.Uploader(up.drive, workers=0)
        self.drain(restored)
        self.assertEqual(sent, [str(a)])
        self.assertTrue(a.exists())

    def test_phone_backup_missing_before_enqueue(self):
        up = self.phone_queue(lambda p: self.fail(p))
        reply = json.loads(phone_cloud.add_video('[]', 'demo', 1, 'title', 'g', True, gdrive.account_key(up.drive.auth), 2))
        self.assertEqual((reply['added'], reply['skipped']), (0, 2))
        self.assertNotIn('已经在', reply['message'])

    def test_cloud_partial_batch(self):
        sent = []
        up = self.phone_queue(lambda p: sent.append(p) or 'id')
        a, b, other = self.put('a'), self.put('b'), self.put('b.part', b'other')
        rows = [dict(filePath=str(p), status='completed') for p in (a, b)]
        b.unlink()
        phone_cloud.add_files(json.dumps(rows), 'demo', 1, str(self.d), 'batch', 'b', True, gdrive.account_key(up.drive.auth))
        self.drain(up)
        self.assertEqual((sent, other.read_bytes()), ([str(a)], b'other'))
        self.assertEqual(up.group_state('b')[0], 'partial')

    def test_cloud_existing_and_pending(self):
        sent = []
        up = self.phone_queue(lambda p: sent.append(p) or 'id')
        a, b = self.put('a'), self.put('b')
        files = [(str(p), ['folder']) for p in (a, b)]
        up.add_many(files[:1], group='g')
        up.add_many(files * 2, group='g')
        self.drain(up)
        self.assertEqual(up.group_state('g')[0], 'done')
        self.assertEqual(sent, [str(a), str(b)])
        self.assertFalse(up.add_many(files, group='again'))

    def test_phone_gallery_outputs(self):
        sent, recycled = [], []
        up = self.phone_queue(lambda p: sent.append(Path(p).name) or 'ok')
        self.swap(gdrive, to_recycle_bin=recycled.append)
        photos = [self.put(f'{i:02}.jpg', bytes([i])) for i in range(1, 11)]
        live = self.put('09.mp4')
        sub = self.put('09.zh.srt', b'not mine')
        other = self.put('notes.txt', b'mine')
        for group, picks in [('first', [photos[0], photos[8], live]), ('next', [photos[3]])]:
            rows = [{'path': str(p), 'identity': gdrive._identity(str(p))} for p in picks]
            # 旧桥只接收第一张的路径。
            arg = str(picks[0]) if hasattr(phone_cloud, '_sidecars') else json.dumps(rows)
            phone_cloud.add_video(arg, 'demo', 1, 'test', group, False, gdrive.account_key(up.drive.auth))
            self.drain(up)
        self.assertEqual(sent, ['01.jpg', '09.jpg', '09.mp4', '04.jpg'])
        self.assertEqual([Path(p).name for p in recycled], sent)
        self.assertEqual((sub.read_bytes(), other.read_bytes()), (b'not mine', b'mine'))
        self.assertEqual([p.read_bytes() for p in photos], [bytes([i]) for i in range(1, 11)])

    def test_phone_batch_manifest(self):
        sent, recycled = [], []
        up = self.phone_queue(lambda p: sent.append(Path(p).name) or 'id')
        self.swap(gdrive, to_recycle_bin=recycled.append)
        root = self.d / 'album'
        root.mkdir()
        a, b = self.put('album/chosen.txt'), self.put('album/mine.txt', b'do not send')
        other = self.put('other.txt', b'other task')
        stamp = gdrive._stamp(a)
        volume = stamp[0] & 0xffffffff if os.name == 'nt' else stamp[0]
        item = dict(relative=a.name, id=f'{volume:x}:{stamp[1]:x}', size=stamp[2], modified=stamp[3])
        row = dict(filePath=str(root), status='completed', outputs=[item, dict(item, relative='../other.txt')])
        old = dict(filePath=str(root), status='completed')
        args = [str(root)] if hasattr(phone_cloud, '_sidecars') else [row, old]
        phone_cloud.add_files(json.dumps(args), 'torrent', 1, str(self.d), 'batch', 'group', False, gdrive.account_key(up.drive.auth))
        self.drain(up)
        self.assertEqual(sent, ['chosen.txt'])
        self.assertEqual(recycled, [str(a)])
        self.assertEqual((b.read_bytes(), other.read_bytes()), (b'do not send', b'other task'))

    def test_phone_history_limits(self):
        """首页和搜索先限制行数，下载页、关键字过滤和原始记录不受影响。"""
        from app.history import History
        history = History(str(self.d / 'recent.db'))
        self.addCleanup(history.conn.close)
        self.swap(bridge, _history=history)
        for i in range(80):
            history.add_record(str(i), 'needle' if i < 65 else 'other', '', '', '', '', f'content://fake/{i}', i)
        full = json.loads(bridge.history_list())
        self.assertEqual(len(full), 80)
        self.assertEqual(json.loads(bridge.history_list('', -1, 40)), full[:40])
        self.assertEqual(json.loads(bridge.history_list('needle', -1, 60)), [row for row in full if row['title'] == 'needle'][:60])
        self.assertEqual(json.loads(bridge.history_list()), full)

    def test_phone_history_outputs(self):
        from app.history import History
        history = History(str(self.d / 'history.db'))
        self.addCleanup(history.conn.close)
        self.swap(bridge, _history=history)
        outputs = [dict(uri=f'content://demo/{i}', number=i, role='image', format='jpg') for i in [1, 9]]
        key = phone_card(15, 720)['key']
        params = [key, 0, outputs[0]['uri'], 4, '']
        if hasattr(bridge, 'history_outputs'):
            params.append(json.dumps(outputs))
        bridge.history_add(*params)
        rid = history.recent()[0]['id']
        self.assertEqual(history.details([rid])[rid].get('outputs'), outputs)
        self.assertEqual(json.loads(bridge.history_outputs(rid)), outputs)
        self.assertIsNone(json.loads(bridge.history_outputs(-1)))

    def test_switch_during_upload(self):
        self.own_queue()
        path = str(self.put('mine.bin', b'mine'))
        def change(p):
            drive.auth.email = 'B'
            return 'old-id'
        drive = self.drive(change)
        recycled = []
        self.swap(gdrive, to_recycle_bin=recycled.append)
        up = gdrive.Uploader(drive, workers=0)
        up.add(path, ['demo'], group='demo', keep_local=False)
        self.drain(up)
        self.assertIsNone(up.uploaded_info(path))
        self.assertFalse(up.group_jobs('demo'))
        self.assertFalse(recycled)
        self.assertEqual(Path(path).read_bytes(), b'mine')
        drive.upload = lambda *a, **k: 'B-id'
        up.add(path, ['demo'], group='demo')
        self.drain(up)
        self.assertEqual(up.uploaded_info(path)['id'], 'B-id')
        drive.auth.logged_in = False
        self.assertFalse(up.pending())
        self.assertFalse(up.uploaded_info(path))
        drive.auth.email, drive.auth.logged_in = 'a', True
        self.assertFalse(up.uploaded_info(path))
        self.assertEqual(up.pending(), 1)
        drive.upload = lambda *a, **k: 'A-id'
        self.drain(up)
        self.assertEqual(up.uploaded_info(path)['id'], 'A-id')
        self.assertEqual(recycled, [path])

    def test_unbound_and_folder(self):
        self.own_queue()
        sent = []
        drive = self.drive(lambda p: sent.append(p) or 'id')
        path = str(self.put('unbound.bin'))
        j = dict(id=1, path=path, folder=['demo'], group='legacy', state='queued', session='', keep_local=True)
        gdrive._save_json(gdrive.QUEUE_PATH, [j])
        self.drain(gdrive.Uploader(drive, workers=0))
        self.assertFalse(sent)
        self.assertEqual(Path(path).read_bytes(), b'demo')
        self.swap(gdrive, FOLDERS_PATH=str(self.d / 'folders.json'))
        with mock.patch.object(gdrive, 'Auth', lambda s: drive.auth):
            real = gdrive.Drive()
        real.find = lambda *a, **k: drive.auth.email + '-folder'
        real._exists = lambda fid: True
        self.assertEqual(real.ensure_folder(['same']), 'A-folder')
        drive.auth.email = 'B'
        self.assertNotIn('A-folder', real.folder_link(['same']))
        self.assertEqual(real.ensure_folder(['same']), 'B-folder')

    @needs('PySide6')
    def test_pc_gallery_menu(self):
        from app import cloud_ui
        self.swap(cloud_ui.icons, icon=lambda *a: None)
        self.swap(cloud_ui, c=lambda *a: None)
        self.own_queue()
        folder = self.d / 'photos'
        folder.mkdir()
        photo, other = self.put('photos/1.jpg'), self.put('photos/2.jpg', b'user')
        t = pc_task(self.d)
        t.filepath = str(folder)
        t.outputs = [dict(path=str(photo), stamp=gdrive._stamp(photo))]
        enabled, sent = [], []
        class Win(cloud_ui.CloudMixin):
            cloud_ready, settings, _cloud_announced = True, SimpleNamespace(cloud_keep_local=True), set()
            task_views, task_lines = {}, {}
            notify = lambda *args: None

        menu = SimpleNamespace(addSeparator=lambda: None, addAction=lambda *a: SimpleNamespace(setEnabled=enabled.append))
        w = Win()
        w.cloud = gdrive.Uploader(self.drive(lambda p: sent.append(p) or 'id'), workers=0)
        w.cloud_task_menu(menu, t)
        self.assertEqual(enabled, [True])
        w.cloud_upload_task(t, manual=True)
        self.drain(w.cloud)
        self.assertEqual(sent, [str(photo)])
        self.assertEqual(other.read_bytes(), b'user')

    @needs('PySide6')
    def test_pc_backup_group_restart(self):
        from app.cloud_ui import CloudMixin
        self.own_queue()
        self.swap(core.DownloadTask, _next_id=1)
        drive = self.drive(lambda path: 'id')

        class Win(CloudMixin):
            cloud_ready, settings, _cloud_announced = True, SimpleNamespace(cloud_keep_local=True), set()
            task_views, task_lines = {}, {}

        w = Win()
        for name in ('old', 'new'):
            w.cloud = gdrive.Uploader(drive, workers=0)
            core.DownloadTask._next_id = 1
            t = pc_task(self.d)
            t.filepath = str(self.put(name))
            t.outputs = None
            w.cloud_upload_task(t)
            w.cloud.flush()
        groups = w.cloud.group_states()[1]
        self.assertEqual(len(groups), 2)
        self.assertEqual([state[4] for _, state in groups.values()], [1, 1])

    @needs('PySide6')
    def test_pc_batch_crash_before_enqueue(self):
        from app import cloud_ui
        self.swap(cloud_ui, _FLAGS_PATH=str(self.d / 'flags.json'))
        self.swap(gdrive, DIR=str(self.d))
        class Win(cloud_ui.CloudMixin):
            def _cloud_activate(win):
                win.cloud, win.cloud_drive = SimpleNamespace(checkpoint=lambda: True), self.drive(None)

            def cloud_upload_batch(self, b):
                raise OSError('full')

        w = Win()
        w._cloud_init()
        w.cloud_flag_batch(12)
        with contextlib.suppress(OSError):
            w.cloud_batch_finished(SimpleNamespace(id=12))
        w._cloud_init()
        self.assertEqual(w._cloud_flags.get('12'), w.cloud_account())

    @needs('PySide6')
    def test_batch_account(self):
        from app import cloud_ui
        self.swap(cloud_ui, _FLAGS_PATH=str(self.d / Path(cloud_ui._FLAGS_PATH).name))
        legacy = self.put('batch_flags.json', b'[10]')
        self.swap(gdrive, DIR=str(self.d))
        sent = []
        class Win(cloud_ui.CloudMixin):
            def _cloud_activate(win):
                win.cloud, win.cloud_drive = SimpleNamespace(checkpoint=lambda: True), self.drive(None)

            def _bg(self, work, done, what):
                done(work())

            def cloud_upload_batch(self, b):
                sent.append(b.id)

        w = Win()
        w._cloud_init()
        b = SimpleNamespace(id='42')
        w.cloud_flag_batch(b.id)
        self.assertEqual(json.loads(legacy.read_text()), [10])  # 2.8.1 只能排整数批次号
        w._cloud_init()
        w.cloud_drive.auth.email = 'B'
        w.cloud_batch_finished(b)
        self.assertFalse(sent)
        w.cloud_drive.auth.email = 'A'
        w.cloud_batch_finished(b)
        self.assertEqual(sent, ['42'])
        w._cloud_init()
        self.assertFalse(w._cloud_flags)

    def test_C2_account(self):
        """账号 A 排队的文件，换成账号 B 以后不能传进 B 的云盘；换回 A，接着传 A 的"""
        sent = []
        drive = self.drive(lambda path: sent.append((drive.auth.email, Path(path).name)) or 'id')
        self.own_queue()
        gdrive.Uploader(drive, workers=0).add(str(self.put('a.bin')), ['demo'])
        drive.auth.email = 'B'
        up = gdrive.Uploader(drive, workers=0)          # 重开软件：从文件里读回排队的
        up.add(str(self.put('b.bin')), ['demo'])
        self.drain(up)
        self.assertEqual(sent, [('B', 'b.bin')])
        drive.auth.email = 'A'
        self.drain(gdrive.Uploader(drive, workers=0))
        self.assertEqual(sent, [('B', 'b.bin'), ('A', 'a.bin')])

    def test_replace_before_resume_and_recycle(self):
        self.own_queue()
        sent, recycled = [], []
        self.swap(gdrive, to_recycle_bin=recycled.append)
        up = gdrive.Uploader(self.drive(lambda p: sent.append(p) or 'file'), workers=0)
        before, during, other = [self.put(s, b'AAAA') for s in ('resume', 'later', 'other')]
        job = up.add(str(before), ['test'], keep_local=False)
        job['session'] = 'old'
        up.add(str(during), ['test'], keep_local=False)

        def change(p):
            old = p.stat()
            p.write_bytes(b'BBBB')
            os.utime(p, ns=(old.st_atime_ns, old.st_mtime_ns))
        change(before)
        save = gdrive._save_json

        def save_then_replace(path, data):
            save(path, data)
            if path == gdrive.UPLOADED_PATH:
                change(during)
        self.swap(gdrive, _save_json=save_then_replace)
        self.drain(up)
        self.assertEqual(sent, [str(during)])
        self.assertEqual(recycled, [])
        for path in (before, during):
            self.assertIsNone(up.uploaded_info(str(path)))
            self.assertEqual(path.read_bytes(), b'BBBB')
        self.assertEqual(other.read_bytes(), b'AAAA')

    @needs('PySide6')
    def test_cloud_volume(self):
        from app.cloud_ui import CloudMixin
        self.own_queue()
        class Win(CloudMixin):
            cloud_ready, settings, _cloud_announced = True, SimpleNamespace(cloud_keep_local=True), set()

        w = Win()
        w.cloud = gdrive.Uploader(self.drive(None), workers=0)
        paths = [str(self.put(str(i))) for i in range(100)]
        saved = []
        save = gdrive._save_queue

        def record(jobs):
            saved.append((len(jobs), threading.current_thread() is threading.main_thread()))
            save(jobs)

        self.swap(gdrive, _save_queue=record)
        self.assertEqual(w._cloud_add([(p, gdrive._stamp(p)) for p in paths] * 2, lambda p: ['demo'], 'title', 'group'), 100)
        if hasattr(w.cloud, 'flush'):
            w.cloud.flush()
        self.assertEqual(saved[:2], [(100, False)])
        self.assertEqual(gdrive.Uploader(w.cloud.drive, workers=0).pending(), 100)
        self.assertEqual([Path(p).read_bytes() for p in paths], [b'demo'] * 100)

    def test_large_replace(self):
        self.own_queue()
        recycled = []
        self.swap(gdrive, to_recycle_bin=recycled.append)
        def upload(path):
            old = os.stat(path)
            with open(path, 'r+b') as f:
                f.seek(25000)
                f.write(b'B')
            os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
            return 'id'
        up = gdrive.Uploader(self.drive(upload), workers=0)
        path = self.put('video', b'A' * 100000)
        up.add(str(path), ['demo'], keep_local=False)
        self.drain(up)
        self.assertFalse(recycled)
        self.assertIsNone(up.uploaded_info(str(path)))
        self.assertEqual(path.read_bytes()[25000:25001], b'B')

    def test_C3_replaced(self):
        """传的时候，同一个位置换成了另一个文件：新文件不能算「已上传」，也不能进回收站。没换过的照常"""
        recycled = []

        def upload(path):
            if path.endswith('changed.bin'):            # 一样大，时间不一样
                Path(path).write_bytes(b'BBBB')
                os.utime(path, (time.time() + 60,) * 2)
            return 'id'

        self.own_queue()
        self.swap(gdrive, to_recycle_bin=lambda path: recycled.append(Path(path).name))
        up = gdrive.Uploader(self.drive(upload), workers=0)
        files = [self.put(name, b'AAAA') for name in ('changed.bin', 'same.bin')]
        for p in files:
            up.add(str(p), ['demo'], keep_local=False)
        self.drain(up)
        got = {p.name: (p.name in recycled, bool(up.uploaded_info(str(p)))) for p in files}
        self.assertEqual(got, {'changed.bin': (False, False), 'same.bin': (True, True)}, '（进了回收站，算已上传）')

    def test_cancel_after_restart(self):
        self.own_store()
        t = pc_task(self.d)
        t._expected_name = str(self.d / 'Ep.1 [HD].mp4')
        t.status = core.PAUSED
        tmp = Path((t.files.temp(t._expected_name) if hasattr(t, 'files') else t._expected_name) + '.part')
        tmp.write_bytes(b'ours')
        other = self.put(tmp.name, b'other') if tmp.parent != self.d else self.put('Ep.1 [HD].mov.part', b'other')
        if hasattr(t, 'files'):
            t.files.collect()
        task_store.save([t])
        loaded, = task_store.load()
        manager().cancel(loaded)
        self.assertFalse(tmp.exists())
        self.assertEqual(other.read_bytes(), b'other')
        self.assertEqual(loaded._expected_name, t._expected_name)

    def test_park_and_pause_again(self):
        t = pc_task(self.d)
        target = str(self.d / 'v.mp4')
        path = t.files.temp(target)
        part = Path(path + '.part')
        part.write_bytes(b'old')
        fastdl.park_partial(str(part), str(part) + '.vdstate')
        part.write_bytes(b'new')
        t.files.collect()
        other = pc_task(self.d)
        other.files.restore(t.files.dump())
        self.assertEqual(other.files.temp(target), path)
        other.files.cleanup()
        self.assertFalse(part.exists())
        self.assertEqual([p.read_bytes() for p in part.parent.glob('*.old-*')], [b'old'])

    def test_no_unrequested_cover(self):
        t = pc_task(self.d)
        tmp = Path(t.files.temp(str(self.d / 'v.mp4')))
        cover = tmp.with_suffix('.jpg')
        cover.write_bytes(b'personal')
        part = Path(str(tmp) + '.part')
        part.write_bytes(b'ours')
        t.files.collect()
        manager().cancel(t)
        self.assertFalse(part.exists())
        self.assertTrue(cover.is_file())
        self.assertEqual(cover.read_bytes(), b'personal')

    def test_exit_during_final_progress_write(self):
        self.own_store()
        t = pc_task(self.d)
        t._expected_name = str(self.d / 'v.mp4')
        path = t.files.temp(t._expected_name)
        part = Path(path + '.part')
        state = Path(str(part) + '.vdstate')
        part.write_bytes(b'bytes')
        state.write_bytes(b'early')
        done, ready = threading.Event(), threading.Event()
        m = manager()

        def final_write(task):
            ready.set()
            for _ in range(100):
                if task._stop:
                    break
                time.sleep(.01)
            time.sleep(.05)
            temp = Path(str(state) + '.tmp')
            temp.write_bytes(b'final')
            temp.replace(state)
            task.files.collect()
            task.status = core.PAUSED
            done.set()

        m._download = final_write
        m.add(t)
        self.assertTrue(ready.wait(2))
        m.pause(t)
        task_store.save(m.tasks)
        self.assertTrue(done.wait(2))
        back, = task_store.load()
        self.assertEqual(back.files.temp(t._expected_name), path)
        self.assertEqual(part.read_bytes(), b'bytes')
        self.assertEqual(state.read_bytes(), b'final')
        manager().cancel(back)
        self.assertFalse(part.exists() or state.exists())

    def test_save_while_still_writing(self):
        self.own_store()
        t = pc_task(self.d)
        t.status = core.RUNNING
        t._expected_name = str(self.d / 'Ep.mp4')
        neighbor = self.put('Ep.mp4.part')
        part = Path(t.files.temp(t._expected_name) + '.part')
        part.write_bytes(b'abc')
        task_store.save([t])
        loaded, = task_store.load()
        manager().cancel(loaded)
        self.assertFalse(part.exists())
        self.assertEqual(neighbor.read_bytes(), b'demo')

    def test_R2_recovery(self):
        """开着「云盘」时加的任务，没下完就重开软件：下完还要传；没开的还是不传"""
        t, other = pc_task(self.d), pc_task(self.d)
        t.cloud, t.cloud_account = True, "account-A"
        self.own_store()
        task_store.save([t, other])
        self.assertEqual([bool(getattr(x, 'cloud', False)) for x in task_store.load()], [True, False])
        self.assertEqual(task_store.load()[0].cloud_account, 'account-A')
        item = task_store._snapshot([t])[0]
        for field in ('cloud', 'cloud_account', 'files', 'expected_name'):
            item.pop(field, None)
        Path(task_store.PATH).write_text(json.dumps([item]), encoding='utf8')
        self.assertFalse(task_store.load()[0].cloud)

    def test_A1_queued_choice(self):
        """手机：排队时选的是 1080p，中间同一个视频又解析了一次（只有 360p 了），下的还得是 1080p"""
        cards = [phone_card(1, 1080), phone_card(1, 360)]
        f = self.put('demo.mp4')
        self.swap(bridge, _download_option=lambda *a, **k: ([str(f)], []))
        got = [json.loads(bridge.download(x['key'], 0, str(self.d), SimpleNamespace(), False))['tag'] for x in cards]
        self.assertEqual(got, [x['options'][0]['tag'] for x in cards])

    def test_A1_clip_retry_history(self):
        """我选的流、另一张卡片、历史去重用的 ID 三者各自独立。"""
        first, second = phone_card(7, 1080), phone_card(7, 360)
        f = self.put('clip.mp4')
        history = mock.Mock()
        self.swap(bridge, _history=history, _clip_reader=lambda *a: SimpleNamespace(total=42),
                  _download_option=lambda *a, **k: ([str(f)], []))
        cb = SimpleNamespace(is_cancelled=lambda: False)
        choice = first['options'][0].get('choice', 0)
        result = json.loads(bridge.clip_prepare(first['key'], choice, 0, 2, str(self.d), cb))
        for stream in result.get('streams', []):
            bridge._clips.pop(stream.get('id'), None)
        self.assertIn('1080p', result['tag'])
        for _ in range(2):
            r = json.loads(bridge.download(first['key'], choice, str(self.d), cb, False))
            self.assertEqual(r['tag'], '1080p')
            bridge.history_add(first['key'], r['choice'], 'content://test', 42)
        self.assertEqual(history.add_record.call_args.args[5], '1080p')
        self.assertEqual(history.add_record.call_args.args[0], first['video_key'])
        self.assertEqual(first['video_key'], second['video_key'])
        self.assertNotEqual(first['key'], second['key'])
        bad = json.loads(bridge.download(second['key'], choice, str(self.d), cb, False))
        self.assertIn('error', bad)
        self.assertEqual(f.read_bytes(), b'demo')

    def test_A1_real_fallback(self):
        f = self.put('demo.mp4')
        key = phone_card(9, 1080)['key']
        info, opts = bridge._infos[key]
        opts = [opts[0], core.QualityOption('SD', 'SD', '360', 'video', 360, streams=[('360', 5)])]
        bridge._infos[key] = info, list(reversed(opts))
        downloader = mock.Mock(side_effect=[ValueError('missing'), ([str(f)], [])])
        hist = mock.Mock()
        self.swap(bridge, _download_option=downloader, _history=hist)
        r = json.loads(bridge.download(key, bridge._choice(opts[0]), str(self.d / 'work'), SimpleNamespace(), False))
        self.assertEqual([x.args[1].format for x in downloader.call_args_list], ['1080', '360'])
        self.assertEqual((r['tag'], r['fallback']), ('SD', '1080p'))
        bridge.history_add(key, r['choice'], 'content://demo', 4)
        self.assertEqual(hist.add_record.call_args.args[5], 'SD')
        self.assertEqual(f.read_bytes(), b'demo')

    def test_A2_release(self):
        """卡片、暂停待重试的任务和列表各自持有。几百个后来者不能挤掉它。"""
        live = phone_card(1, 720)['key']
        other = phone_card(2, 720)['key']
        sheet = bridge._list_sheet({'kind': 'list', 'entries': []})['key']
        retain = getattr(bridge, 'retain_result', lambda k: None)
        release = getattr(bridge, 'release_result', lambda k: None)
        retain(live)
        retain(live)
        retain(sheet)
        release(live)
        release(sheet)
        for i in range(300):
            k = phone_card(i + 3, 720)['key']
            release(k)
            self.assertNotIn(k, bridge._infos)
        release(live)
        self.assertIn(live, bridge._infos)
        self.assertIn(sheet, bridge._cols)
        release(live)
        release(sheet)
        self.assertNotIn(live, bridge._infos)
        self.assertNotIn(sheet, bridge._cols)
        self.assertIn(other, bridge._infos)
        release(other)

    def test_settings_migration(self):
        self.swap(secure_store, _backend=(lambda b: b[::-1], lambda b: b[::-1]))
        path = self.d / 'config.json'
        self.swap(config, CONFIG_PATH=str(path))
        neighbor = self.put('mine.json', b'unchanged')
        data = dict(proxy='http://user:fake-proxy@localhost', yt_api_key='fake-youtube-key', theme='dark',
                    extra={'other': 42})
        path.write_text(json.dumps(data), 'utf8')
        settings = config.Settings.load()
        for saving in (False, True):
            if saving:
                settings.save()
            self.assertFalse(any(value in path.read_bytes() for value in (b'fake-proxy', b'fake-youtube-key')))
            settings = config.Settings.load()
            self.assertEqual((settings.proxy, settings.yt_api_key), (data['proxy'], data['yt_api_key']))
            self.assertEqual((settings.theme, settings.extra['other']), ('dark', 42))
        settings.proxy = settings.yt_api_key = ''
        settings.save()
        self.assertEqual((config.Settings.load().proxy, config.Settings.load().yt_api_key), ('', ''))
        self.assertEqual(neighbor.read_bytes(), b'unchanged')

    def test_locked_settings_survive(self):
        path = self.d / 'config.json'
        self.swap(config, CONFIG_PATH=str(path))
        self.swap(secure_store, _backend=(lambda b: b[::-1], lambda b: b[::-1]))
        config.Settings(proxy='test-secret').save()
        original = path.read_bytes()
        with mock.patch.object(secure_store, 'unprotect', side_effect=OSError('locked')):
            s = config.Settings.load()
            self.assertFalse(s.proxy)
            s.theme = 'dark'
            s.save()
        self.assertEqual(config.Settings.load().proxy, 'test-secret')
        self.assertNotIn(b'test-secret', original)
        self.assertNotIn(b'test-secret', path.read_bytes())

    def test_queue_migration(self):
        self.own_queue()
        self.swap(secure_store, _backend=(lambda b: b[::-1], lambda b: b[::-1]))
        path = self.put('resume.bin')
        neighbor = self.put('notes.txt', b'no changes')
        old = dict(id=9, path=str(path), state='queued', session='fake-session-old', group='old')
        gdrive._save_json(gdrive.QUEUE_PATH, [old])
        drive = self.drive(None)
        up = gdrive.Uploader(drive, workers=0)
        self.assertFalse(any(b'fake-session' in p.read_bytes() for p in self.d.iterdir()))
        self.assertEqual(up.pending(), 0)
        job = up.add(str(path), ['demo'])
        with up._lock:
            job['session'] = 'fake-session-new'
            up._persist()
        up.flush()
        self.assertFalse(any(b'fake-session' in p.read_bytes() for p in self.d.iterdir()))
        back = gdrive.Uploader(drive, workers=0)
        self.assertEqual(back.jobs[job['id']]['session'], 'fake-session-new')
        self.assertEqual(back.pending(), 1)
        self.assertEqual(neighbor.read_bytes(), b'no changes')
        self.assertEqual(path.read_bytes(), b'demo')

    def test_fallback_urls(self):
        self.own_store()
        t = pc_task(self.d)
        urls = ['https://example.invalid/backup']
        t.video.info = {'formats': [dict(format_id='137', url='https://example.invalid/main', url_candidates=urls)]}
        task_store.save([t])
        restored, = task_store.load()
        self.assertEqual(restored.video.info['formats'][0].get('url_candidates'), urls)

    def test_nested_headers(self):
        t = pc_task(self.d)
        headers = {'Proxy-Authorization': 'bad1', 'x-Api-Key': 'bad2', 'referer': 'https://example.invalid/'}
        t.video.info = {'cookies': 'bad0', 'extra': 'bad9', 'formats': [
            {'format_id': '137', 'url': 'https://example.invalid/v', 'http_headers': headers,
             'fragments': [{'path': '1.ts', 'http_headers': headers, 'cookies': 'bad3'}]},
            {'format_id': '999', 'url': 'bad4'}],
            'vd_gallery': [{'url': 'pic', 'live': {'url': 'pair', 'cookies': 'bad5', 'http_headers': headers}}],
            'subtitles': {'en': [{'url': 'sub', 'http_headers': headers}]}}
        slim = task_store.slim_info(t.video.info, t.option)
        self.assertNotIn('bad', json.dumps(slim))
        self.assertEqual(slim['formats'][0]['fragments'][0]['path'], '1.ts')
        self.assertEqual(slim['vd_gallery'][0]['live']['url'], 'pair')
        self.assertEqual(slim['subtitles']['en'][0]['http_headers'], {'referer': 'https://example.invalid/'})
        self.assertIn('bad', json.dumps(t.video.info))
        text = logsafe.redact("https://e.invalid/p?design=ok&other-signature=bad6#bad7 cOokiE: bad8")
        self.assertIn('design=ok', text)
        self.assertNotIn('bad', text)

    def test_P1_snapshot(self):
        """没下完的任务存进文件：Cookie、认证头一个都不能留（套在图文里面的也算）；接着下要用的都还在"""
        t = pc_task(self.d)
        t.video.info = {'http_headers': {'Cookie': 'test1', 'Authorization': 'Bearer test2', 'Referer': 'https://example.invalid/'},
                        'vd_gallery': [{'url': 'https://example.invalid/1.jpg', 'http_headers': {'Cookie': 'test3', 'User-Agent': 'demo'}}]}
        self.own_store()
        task_store.save([t])
        saved = Path(task_store.PATH).read_text(encoding='utf-8')
        self.assertEqual([s for s in ('test1', 'test2', 'test3') if s in saved], [])
        again, = task_store.load()
        self.assertEqual(again.video.info, {'http_headers': {'Referer': 'https://example.invalid/'},
                                            'vd_gallery': [{'url': 'https://example.invalid/1.jpg', 'http_headers': {'User-Agent': 'demo'}}]})

    def test_P2_feedback(self):
        """日志打码：带前缀的 xx_token、网址 # 后面的部分也要打掉；是哪个网址还看得出来"""
        said = logsafe.redact('解析失败 https://example.invalid/a?token=dummy&hy_token=example_value#private_fragment')
        self.assertEqual([s for s in ('dummy', 'example_value', 'private_fragment') if s in said], [])
        self.assertIn('解析失败 https://example.invalid/a?', said)

    def test_plain_replaced(self):
        text = b'.example.invalid\tTRUE\t/\tTRUE\t0\tsid\tsimulated\n'
        plain = self.put('test.txt', text)
        personal = self.put('personal.txt', b'notes')
        self.swap(core, COOKIE_DIR=str(self.d), imported_plain=[], startup_log=[])
        def changed(path, cookies):
            Path(path).write_bytes(b'encrypted')
            plain.write_bytes(b'user document')
        self.swap(secure_store, save_cookies=changed)
        core._encrypt_plain_cookies()
        self.assertTrue(plain.exists())
        self.assertEqual(plain.read_bytes(), b'user document')
        self.assertEqual(personal.read_bytes(), b'notes')
        self.assertFalse(core.imported_plain)
        self.assertTrue(any('未删除' in msg for _, msg in core.startup_log))

    def test_P3_import(self):
        """明文的 Cookie 文件加密导入以后删不掉：不能说「已经删了」。删得掉的照常删，照常说"""
        text = b'.example.invalid\tTRUE\t/\tTRUE\t0\tsid\tsimulated\n'
        busy = self.put('busy.txt', text)
        self.swap(core, COOKIE_DIR=str(self.d), imported_plain=[], startup_log=[])
        self.swap(secure_store, save_cookies=lambda path, cookies: Path(path).write_bytes(b'demo'))
        with mock.patch.object(secure_store.os, 'remove', side_effect=PermissionError('busy')):
            core._encrypt_plain_cookies()
            self.assertFalse(busy.exists() and busy.name in core.imported_plain, '明文的 Cookie 文件还在，却说已经删了')
        self.assertEqual(busy.read_bytes(), text)
        fine = self.put('fine.txt', text)
        core._encrypt_plain_cookies()
        self.assertEqual((fine.exists(), (self.d / 'fine.bin').exists(), fine.name in core.imported_plain), (False, True, True))


# ---------------------------------------------------------------- 出了事兜得住

@needs('PySide6')
class PanClientTest(Case):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication(['audit', '-platform', 'offscreen'])

    def test_preserved_login_is_not_a_new_install(self):
        from app import pan
        old = self.d / 'previous'
        old.mkdir()
        other = old / 'accounts.dat'
        other.write_bytes(b'other login')
        backup = self.d / 'accounts.dat.broken'
        backup.write_bytes(b'preserved')
        self.swap(pan, OLD_PANDL_DIR=str(old), DATA_DIR=str(self.d))
        pan.migrate_pandl_accounts()
        self.assertFalse((self.d / 'accounts.dat').exists())
        self.assertEqual((other.read_bytes(), backup.read_bytes()), (b'other login', b'preserved'))
        backup.unlink()
        pan.migrate_pandl_accounts()
        self.assertEqual((self.d / 'accounts.dat').read_bytes(), b'other login')

    def test_login_warning(self):
        from app import gui
        win = SimpleNamespace(notice=mock.Mock(), _pan_retry_engine=mock.Mock(), _pan_apply_proxy=mock.Mock(),
                              pan_batches={}, settings_panel=None, _pan_receipts={'previous': -1})
        gui.MainWindow._pan_on_ready(win, {'loginWarning': '已备份'})
        self.assertEqual({}, win._pan_receipts)
        win.notice.show_notice.assert_called_once_with('已备份')
        gui.MainWindow._pan_on_ready(win, {'loginWarning': '已备份', 'cleanup': {'retained': 3, 'pending': 2}})
        warning = win.notice.show_notice.call_args.args[0]
        self.assertIn('已备份', warning)
        self.assertIn('保留 3', warning)
        self.assertIn('待清理 2', warning)

    def test_bad_line_then_exit(self):
        from app import pan
        client = pan.Engine()
        client._stopping = True
        client.alive, client.total_speed = True, 100
        client.tasks = {'a': {'id': 'a', 'status': 'running'}}
        ev, box = threading.Event(), {}
        client._waiters[7] = ev, box
        client.proc = SimpleNamespace(stdout=[b'[]', b'{"id":1,"result":8}', b'null'], poll=lambda: 1)
        got = []
        client._send = lambda msg: True
        client.call('ping', callback=lambda result, error: got.append(result))
        try:
            client._read_stdout(client.proc)
        except AttributeError:
            pass
        self.assertEqual((got, ev.is_set(), bool(box.get('error')), client.alive, client.total_speed, client.tasks),
                         ([8], True, True, False, 0, {}))

    def test_exit_wakes_waiter(self):
        from app import pan
        client = pan.Engine()
        client._stopping = True
        sent = threading.Event()
        client._send = lambda msg: sent.set() or True
        def run():
            with contextlib.suppress(RuntimeError):
                client.call_sync('ping', timeout=2)
        worker = threading.Thread(target=run)
        worker.start()
        self.assertTrue(sent.wait(1))
        client._on_exit(3)
        worker.join(0.5)
        self.assertFalse(worker.is_alive())

    def test_timeout_once(self):
        from app import pan
        from PySide6.QtCore import QEventLoop, QTimer
        client = pan.Engine()
        sent, got = [], []
        client._send = lambda msg: sent.append(msg) or True
        with mock.patch.object(pan, 'REQUEST_TIMEOUT', {'ping': 0.025}, create=True):
            rid = client.call('ping', callback=lambda result, err: got.append((result, err)))
            loop = QEventLoop()
            QTimer.singleShot(180, loop.quit)
            loop.exec()
        client._dispatch({'id': rid, 'result': 'late'})
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0][1])
        self.assertEqual(sent[-1]['method'], 'cancel')
        self.assertFalse(client._callbacks)

    def test_task_list_timeout(self):
        from app import pan
        client = pan.Engine()
        sent = []
        client._send = lambda msg: sent.append(msg['method']) or True
        client._dispatch({'event': 'ready', 'data': {}})
        if hasattr(client, '_expire'):
            client._expire(1)
        self.assertEqual(sent.count('listTasks'), 2)
        client._dispatch({'id': 1, 'result': []})  # 迟到的空表不能把活跃的批次当成已删除
        done = {'id': 'new', 'status': 'completed'}
        client._dispatch({'event': 'tasks', 'data': {'updated': [done]}})
        self.assertFalse(client.tasks_loaded)
        client._dispatch({'id': 2, 'result': [{'id': 'old', 'status': 'paused'}, done]})
        self.assertTrue(client.tasks_loaded)
        self.assertEqual(set(client.tasks), {'old', 'new'})
        self.assertFalse(client._timers)

    def test_task_list_retry_notice(self):
        from app import gui, pan
        client = pan.Engine()
        client.start = mock.Mock()
        sent, refreshes = [], []
        win = SimpleNamespace(pan=client, settings=SimpleNamespace(download_dir='test'),
                              notice=mock.Mock(), _append_log=mock.Mock(),
                              _pan_refresh_views=lambda: refreshes.append((client._list_failed, len(sent))))
        for name in ('_pan_failed', '_pan_retry_engine'):
            setattr(win, name, getattr(gui.MainWindow, name).__get__(win))
        client.failed.connect(win._pan_failed)
        client._send = lambda msg: sent.append(msg['method']) or True
        client._dispatch({'event': 'ready', 'data': {}})
        for rid, result in enumerate([None, {}, [{'id': 'a'}, None]], 1):
            client._dispatch({'id': rid, 'result': result})
        self.assertTrue(client.alive)
        self.assertFalse(client.tasks_loaded)
        self.assertEqual(sent, ['listTasks'] * 3)
        msg, button, retry = win.notice.show_notice.call_args.args
        self.assertIn('列表', msg)
        self.assertEqual(button, '重试')
        self.assertEqual(refreshes, [(True, 3)])
        retry()
        retry()
        self.assertEqual(refreshes, [(True, 3), (False, 4), (False, 4)])
        self.assertEqual(sent, ['listTasks'] * 4)
        client.start.assert_not_called()
        client._dispatch({'id': 4, 'result': []})
        self.assertTrue(client.tasks_loaded)
        client._dispatch({'event': 'ready', 'data': {}})
        client._stopping = True
        client._on_exit(1)
        self.assertEqual(sent, ['listTasks'] * 5)
        self.assertFalse(client._callbacks)

    def test_async_paste(self):
        from app import gui, pan
        client = pan.Engine()
        client.alive = True
        client.call_sync = mock.Mock(return_value=None)
        client.call = mock.Mock()
        win = SimpleNamespace(pan=client, fresh=False, notify=mock.Mock(), _submit_urls=lambda urls: 0)
        win.tg_detect = gui.MainWindow.tg_detect.__get__(win)
        win._pan_submit_links = win._tg_submit_links = lambda links: 0
        gui.MainWindow._submit_text(win, 'https://pan.quark.cn/s/test https://t.me/demo/4')
        self.assertFalse(client.call_sync.called)
        self.assertEqual({x.args[0] for x in client.call.call_args_list}, {'detect', 'tgDetect'})

    def test_paste_during_edit(self):
        from app import gui, pan
        client = pan.Engine()
        client.alive = True
        client.call_sync = mock.Mock(return_value={})
        client.call = mock.Mock()
        edit = mock.Mock()
        edit.text.return_value = 'https://pan.quark.cn/s/test https://t.me/demo/4'
        win = SimpleNamespace(pan=client, fresh=False, composer=edit, notify=mock.Mock(),
                              _notify_submitted=mock.Mock(), _submit_urls=lambda urls: 0,
                              _pan_submit_links=mock.Mock(return_value=0), _tg_submit_links=mock.Mock(return_value=0))
        for name in ('tg_detect', '_submit_text', '_submit_detected'):
            if hasattr(gui.MainWindow, name):
                setattr(win, name, getattr(gui.MainWindow, name).__get__(win))
        gui.MainWindow._parse_input(win)
        edit.text.return_value = '新输入的文字'
        replies = {c.args[0]: c.args[2] for c in client.call.call_args_list}
        self.assertEqual(len(replies), 2)
        replies['tgDetect']([{'url': 'https://t.me/demo/4'}], '')
        win._tg_submit_links.assert_not_called()
        replies['detect']({'shares': [{'id': 'test'}]}, '')
        win._notify_submitted.assert_called_once_with((0, 2))
        edit.clear.assert_not_called()

    def test_engine_retry_notice(self):
        from app import gui, pan
        client = pan.Engine()
        client.start = mock.Mock()
        refreshes = []
        win = SimpleNamespace(pan=client, settings=SimpleNamespace(download_dir='test'),
                              notice=mock.Mock(), _append_log=mock.Mock(),
                              _pan_refresh_views=lambda: refreshes.append(client.start.call_count))
        for name in ('_pan_failed', '_pan_retry_engine'):
            self.assertTrue(hasattr(gui.MainWindow, name))
            setattr(win, name, getattr(gui.MainWindow, name).__get__(win))
        client.failed.connect(win._pan_failed)
        client._fail('offline')
        msg, button, retry = win.notice.show_notice.call_args.args
        self.assertTrue(msg)
        self.assertEqual(button, '重试')
        self.assertEqual(refreshes, [0])
        retry()
        client.start.assert_called_once_with('test')
        client.proc = SimpleNamespace(poll=lambda: None)
        retry()
        self.assertEqual(client.start.call_count, 1)
        self.assertEqual(refreshes, [0, 1, 1])

    def test_dead_engine_clears_progress(self):
        from app import pan
        client = pan.Engine()
        client.tasks = {'t': {'status': 'running'}}
        client.total_speed = 400
        client._fail('offline')
        self.assertEqual((client.total_speed, client.tasks), (0, {}))

    def test_restart_budget(self):
        from app import pan
        for ready in (False, True):
            with self.subTest(ready=ready):
                client = pan.Engine()
                client.call = mock.Mock()
                with mock.patch.object(pan, 'QTimer') as timer:
                    for _ in range(6):
                        if ready:
                            client._dispatch({'event': 'ready', 'data': {}})
                        client._on_exit(1)
                    self.assertEqual(timer.singleShot.call_count, 3)

    def test_stable_run(self):
        from app import pan
        client = pan.Engine()
        client.call = mock.Mock()
        with mock.patch.object(pan, 'QTimer'), mock.patch.object(pan.time, 'monotonic', return_value=1) as now:
            client._restarts = 2
            client._dispatch({'event': 'ready', 'data': {}})
            self.assertEqual(client._restarts, 2)
            now.return_value = 900
            client._on_exit(1)
            self.assertEqual(client._restarts, 1)


class StabilityTest(Case):
    def test_disk_errors_first(self):
        cases = [(OSError(errno.ENOSPC, 'full'), '磁盘空间不足'),
                 (OSError(errno.EFBIG, 'large'), '文件太大'),
                 (OSError(errno.EIO, 'io'), '磁盘'),
                 (RuntimeError('Unable to download video: [WinError 112] 磁盘空间不足'), '磁盘空间不足'),
                 (RuntimeError('Unable to download video: No space left on device'), '磁盘空间不足')]
        for exc, expected in cases:
            with self.subTest(exc=exc):
                try:
                    raise RuntimeError('Unable to download video: ' + str(exc)) from exc
                except RuntimeError as wrapped:
                    self.assertIn(expected, core.friendly_error(wrapped)[0])
        self.assertEqual(core.friendly_error(ConnectionError('Connection reset'))[0], core.NETWORK_FAIL)

    def test_fast_write_stops(self):
        for code in (errno.ENOSPC, errno.EIO):
            with self.subTest(code=code):
                def reply(*args):
                    stream = io.BytesIO(b'bytes')
                    stream.status = 206
                    return stream
                opener = mock.Mock(side_effect=reply)
                dl = fastdl.FastDownloader(['http://test.invalid'], {}, str(self.d / 'part'), opener, total_hint=5)
                dl._segs = [fastdl._Seg(0, 5)]
                me = fastdl._Conn(0)
                me.file = mock.Mock()
                me.file.write.side_effect = OSError(code, 'write failure')
                with mock.patch.object(fastdl, 'RETRY_STEP', 0):
                    dl._work(me, None)
                self.assertEqual((opener.call_count, dl.done, dl._fatal.errno), (1, 0, code))


    def test_fallback_logs(self):
        """非预期异常走降级分支时，不能静默吞掉。"""
        import ast
        root = Path(ROOT) / 'app'
        silent = []
        for name in ('bilibili', 'browser', 'comments', 'core_update', 'fastfd', 'fragfix', 'gdrive',
                     'gui', 'bili_mixin', 'history_page', 'sidebar', 'update_mixin', 'results_page',
                     'fmt', 'ui_kit', 'result_card', 'task_views', 'history_rows', 'sidebar_widgets',
                     'library_ui', 'page_sniff', 'pan', 'proc_job', 'runtime_update', 'ui'):
            for node in ast.walk(ast.parse((root / (name + '.py')).read_text(encoding='utf-8'))):
                if (isinstance(node, ast.ExceptHandler) and isinstance(node.type, ast.Name) and node.type.id == 'Exception'
                        and isinstance(node.body[0], ast.Pass)):
                    silent.append((name, node.lineno))
        self.assertEqual(silent, [])

    @needs('PySide6')
    def test_history_fallback(self):
        from app import gui
        window = SimpleNamespace(history=mock.Mock())
        window.history.lookup.side_effect = ValueError('token=TestOnly123')
        with self.assertLogs('app', level='INFO') as seen:
            self.assertEqual(gui.MainWindow._history_of(window, pc_task(self.d).video), [])
        self.assertNotIn('TestOnly123', str(seen.output))


    def test_one_failure_log(self):
        m = manager()
        task = pc_task(self.d)
        with self.assertLogs('app', level='ERROR') as seen:
            m._download_gallery(task)
        self.assertEqual(task.status, core.FAILED)
        self.assertEqual(len(seen.output), 1)
        self.assertIn(task.error, seen.output[0])


    def test_concurrent_save(self):
        from concurrent.futures import ThreadPoolExecutor
        self.swap(config, CONFIG_PATH=self.d / 'settings.json')
        first, second, release = threading.Event(), threading.Event(), threading.Event()
        write = config.fsutil.write_json

        def slow(path, data, **kw):
            if data['nickname'] == 'old':
                first.set()
                release.wait(3)
            else:
                second.set()
            write(path, data, **kw)

        with mock.patch.object(config.fsutil, 'write_json', slow), ThreadPoolExecutor(2) as pool:
            a = pool.submit(config.Settings(nickname='old').save)
            self.assertTrue(first.wait(2))
            b = pool.submit(config.Settings(nickname='new').save)
            try:
                self.assertFalse(second.wait(0.25), '前一次保存没写完，后一次已经在替换同一个文件')
            finally:
                release.set()
            a.result()
            b.result()
        self.assertEqual(config.Settings.load().nickname, 'new')

    def test_R1_config(self):
        """设置文件写坏了一处：照样打得开，坏的那一项用默认值，别的设置都还在"""
        self.swap(config, CONFIG_PATH=self.d / 'config.json')
        bad = {}
        for data in ([], {'connections': 'bad'}, {'extra': None}):
            config.CONFIG_PATH.write_text(json.dumps({**data, 'nickname': 'demo', 'max_concurrent': 5} if data else data))
            try:
                s = config.Settings.load()
                got = (s.connections, s.nickname, s.max_concurrent)
                if got != ((8, 'demo', 5) if data else (8, '', 3)):
                    bad[json.dumps(data)] = got
            except Exception as e:  # noqa: BLE001
                bad[json.dumps(data)] = repr(e)
        self.assertEqual(bad, {})

    def test_R1_tasks(self):
        """任务文件的内容是 null：当成没有任务，不能抛错"""
        self.own_store()
        Path(task_store.PATH).write_text('null')
        try:
            got = task_store.load()
        except Exception as e:  # noqa: BLE001
            got = repr(e)
        self.assertEqual(got, [])

    def test_R1_mixed_files(self):
        self.own_store()
        self.swap(config, CONFIG_PATH=str(self.d / 'config.json'))
        neighbor = self.put('tasks.json.broken', b'mine')
        for path, load, save in ((Path(config.CONFIG_PATH), config.Settings.load, lambda s: s.save()),
                                 (Path(task_store.PATH), task_store.load, task_store.save)):
            for raw in (b'', b'{"x":', b'null', b'42'):
                with self.subTest(name=path.name, raw=raw):
                    path.write_bytes(raw)
                    save(load())
                    self.assertTrue(any(p.read_bytes() == raw for p in self.d.glob(path.name + '.broken*')))
        Path(config.CONFIG_PATH).write_text('{"nickname":"old","theme":[],"save_subs":"false","font_scale":null}')
        s = config.Settings.load()
        self.assertEqual((s.nickname, s.theme, s.save_subs, s.font_scale, s.tour_shown), ('old', 'system', True, 100, True))
        item, = task_store._snapshot([pc_task(self.d)])
        raw = json.dumps([None, dict(item, option=3), dict(item, option=dict(item['option'], future=True)),
                          dict(item, downloaded='?', overwrite='false', progress=[]), dict(item, video={})]).encode()
        Path(task_store.PATH).write_bytes(raw)
        tasks = task_store.load()
        self.assertEqual([(t.video.title, t.status, t.downloaded, t.overwrite) for t in tasks],
                         [('Ep', core.PAUSED, 0, False)] * 2)
        task_store.save(tasks)
        self.assertEqual(len(task_store.load()), 2)
        self.assertTrue(any(p.read_bytes() == raw for p in self.d.glob('tasks.json.broken*')))
        self.assertEqual(neighbor.read_bytes(), b'mine')

    def test_R1_subtitle_snapshot(self):
        self.own_store()
        task_store.save([pc_task(self.d), pc_task(self.d)])
        path = Path(task_store.PATH)
        rows = json.loads(path.read_bytes())
        rows[0]['video']['title'] = 'keep'
        rows[1]['video']['info'] = {'language': 99, 'automatic_captions': {'en': []},
                                    'formats': [{'language': ['en'], 'language_preference': 'bad'},
                                                {'language': 'en', 'language_preference': 2}]}
        raw = json.dumps(rows).encode()
        path.write_bytes(raw)
        saved = task_store.load()
        self.assertEqual(task_store.save([*saved, pc_task(self.d)]), 3)
        self.assertEqual([t.video.title for t in task_store.load()], ['keep', 'Ep', 'Ep'])
        self.assertTrue(any(p.read_bytes() == raw for p in self.d.glob('tasks.json.broken*')))

    def test_R1_optional_stream_id(self):
        self.own_store()
        image = core.build_options({'url': 'https://example.invalid/file', 'ext': 'png',
                                    'vcodec': 'none', 'acodec': 'none'})[0]
        audio = core.QualityOption('MP3', 'MP3', 'best', 'audio', convert='mp3', streams=[(None, 0)])
        numeric = core.QualityOption('HD', 'HD', '137', 'video', streams=[(137, 800)])
        tasks = []
        for option in (image, audio, numeric):
            task = pc_task(self.d)
            task.option = option
            tasks.append(task)
        task_store.save(tasks)
        self.assertEqual([t.option for t in task_store.load()], [image, audio, numeric])
        self.assertFalse(list(self.d.glob('tasks.json.broken*')))

    def test_R1_block_overwrite(self):
        self.own_store()
        self.swap(config, CONFIG_PATH=str(self.d / 'config.json'))
        for path, load, save in ((Path(config.CONFIG_PATH), config.Settings.load, lambda s: s.save()),
                                 (Path(task_store.PATH), task_store.load, task_store.save)):
            path.write_bytes(b'{"broken"')
            with mock.patch('tempfile.NamedTemporaryFile', side_effect=OSError(28, 'full')):
                data = load()
            try:
                save(data)
            except OSError:
                pass
            self.assertEqual(path.read_bytes(), b'{"broken"')

    def test_R1_bad_media(self):
        self.own_store()
        item, = task_store._snapshot([pc_task(self.d)])
        raw = [dict(item, section=[0, 5], option=dict(item['option'], size=100), video=dict(item['video'], duration=None, info={'duration': 'bad'})),
               dict(item, pick='oops'), dict(item, option=dict(item['option'], streams=['ab'])), item]
        Path(task_store.PATH).write_text(json.dumps(raw), encoding='utf-8')
        tasks = task_store.load()
        self.assertEqual(len(tasks), 2)
        for task in tasks:
            manager().restore(task)
        self.assertEqual(task_store.save(tasks), 2)

    def test_R3_slot_and_retry(self):
        seen, logs = [], []
        m = core.DownloadManager(lambda: config.Settings(max_concurrent=1),
                                 lambda t: seen.append((t, t.status)), lambda lv, msg: logs.append(msg))
        a, b = pc_task(self.d), pc_task(self.d)
        m.tasks = [a, b]
        def download(task):
            if task is a and (a, core.FAILED) not in seen:
                raise RuntimeError('early error')
            m._finish(task)
        m._download = download
        def run(**kw):
            return SimpleNamespace(start=lambda: kw['target'](*kw['args']))
        with mock.patch.object(threading, 'Thread', run), self.assertLogs('app', level='ERROR') as file_log:
            try:
                m._schedule()
            except RuntimeError:
                pass
            self.assertEqual(seen.count((a, core.FAILED)), 1)
            self.assertEqual(b.status, core.DONE)
            self.assertFalse(any('early error' in x for x in logs))  # 只记文件，避免重复
            self.assertEqual(len(file_log.output), 1)
            self.assertIn('Traceback', file_log.output[0])
            self.assertIn('early error', file_log.output[0])
            m.resume(a)
        self.assertEqual((m._running, a.status), (0, core.DONE))

    def test_R3_cleanup_before_resume(self):
        t = pc_task(self.d)
        t.status = core.PAUSED
        other = self.put('other.part')
        m = manager()
        m.tasks = [t]
        started = []
        # 在取消清理中途插入一次继续，不能让新下载和旧清理同时写。
        with mock.patch.object(m, '_cleanup_partial', side_effect=lambda task: m.resume(task)), \
                mock.patch.object(m, '_schedule', side_effect=lambda: started.append(t.status)):
            m.cancel(t)
        self.assertEqual((t.status, started, other.read_bytes()), (core.CANCELED, [], b'demo'))

    def test_R3_cancel_wins_pause(self):
        task = pc_task(self.d)
        task.status = core.RUNNING
        m = manager()
        m.cancel(task)
        m.pause(task)
        self.assertEqual(task._stop, 'cancel')

    def test_R3_worker(self):
        """开始下载之前就出了错：任务要变成「失败」、写着为什么，不能一直「下载中」"""
        m = manager()
        m._running = 1
        t = pc_task(self.d)
        t.status, t._slot = core.RUNNING, True
        with mock.patch.object(core, 'yt', side_effect=RuntimeError('simulated initialization failure')):
            try:
                m._worker(t)
            except RuntimeError:
                pass
        self.assertEqual((t.status, m._running, bool(t.error)), (core.FAILED, 0, True))

    def test_R4_retry(self):
        self.own_store()
        other = self.put('tasks.json.tmp', b'mine')
        replace = os.replace
        errors = [OSError(28, 'full')]
        def recover(*args):
            if errors:
                raise errors.pop()
            replace(*args)
        old_seq = task_store._next_seq()
        with mock.patch.object(task_store.os, 'replace', recover):
            task_store.save_async([pc_task(self.d)])
            writer = task_store._writer
            if writer:
                writer.join(3)
        task_store._write([{}], old_seq)
        self.assertEqual(len(task_store.load()), 1)
        task_store.save([])
        self.assertEqual(other.read_bytes(), b'mine')

    def test_R4_slow_snapshot(self):
        self.own_store()
        old, new = pc_task(self.d), pc_task(self.d)
        old.downloaded, new.downloaded = 3, 7
        snapshot = task_store._snapshot
        def reenter(tasks):
            items = snapshot(tasks)
            if tasks == [old]:
                task_store.save([new])
            return items
        with mock.patch.object(task_store, '_snapshot', reenter):
            task_store.save([old])
        self.assertEqual(task_store.load()[0].downloaded, 7)

    def test_R4_write_failure(self):
        """任务文件没写成（磁盘满）：不能当成写过了，不然后面的也不再写"""
        self.own_store()
        before = task_store._written
        with mock.patch.object(task_store.os, 'replace', side_effect=OSError('simulated full disk')), self.assertRaises(OSError):
            task_store.save([pc_task(self.d)])
        self.assertEqual(task_store._written, before, '没写成，却记成已经写过了')

    def test_B1_backoff(self):
        """B站 一直说「请求太频繁」：最后一次失败以后不用再白等"""
        session = SimpleNamespace(get=lambda *a, **k: SimpleNamespace(status_code=412))
        with mock.patch.object(bili_lists.time, 'sleep') as sleep, self.assertRaises(bili_lists.ListError):
            bili_lists._get(session, '/demo', {})
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [2, 5])


# ---------------------------------------------------------------- 标记自己

class KnownBugTest(unittest.TestCase):
    """@known_bug 只放过「还是那个毛病」：修好了、不过的样子变了、测试自己出错，都要报出来"""

    def run_one(self, body):
        class T(unittest.TestCase):
            @known_bug('9X-00', '^1 != 2')
            def test(self):
                body(self)
        r = unittest.TestResult()
        said = io.StringIO()
        with contextlib.redirect_stderr(said):
            T('test').run(r)
        return r.wasSuccessful(), len(r.expectedFailures), len(r.unexpectedSuccesses), len(r.skipped), said.getvalue()

    def test_still_there(self):
        self.assertEqual(self.run_one(lambda t: t.assertEqual(1, 2)), (True, 1, 0, 0, ''))

    def test_fixed(self):
        ok, _, surprise, _, said = self.run_one(lambda t: None)
        self.assertEqual((ok, surprise), (False, 1))
        self.assertIn('已经好了：去掉 @known_bug', said)

    def test_fails_for_another_reason(self):
        ok, _, surprise, _, said = self.run_one(lambda t: t.assertEqual(3, 4))
        self.assertEqual((ok, surprise), (False, 1))
        self.assertIn('AssertionError: 3 != 4', said)

    def test_broken_test(self):
        """代码改了名字，测试自己跑不起来"""
        ok, _, surprise, _, said = self.run_one(lambda t: core.no_such_name)
        self.assertEqual((ok, surprise), (False, 1))
        self.assertIn('no_such_name', said)

    def test_skip(self):
        self.assertEqual(self.run_one(lambda t: t.skipTest('没装')), (True, 0, 0, 1, ''))


# ---------------------------------------------------------------- 两个量一量的实验（不是测试）

def measure_memory():
    release = getattr(bridge, 'release_result', lambda k: None)
    release(phone_card(1, 720)['key'])
    tracemalloc.start()
    for i in range(2, 302):
        release(phone_card(i, 720, 65536)['key'])
    gc.collect()
    print(f'留着 {len(bridge._infos)} 个解析结果，{tracemalloc.get_traced_memory()[0] / 1e6:.0f} MB')


def measure_volume():
    for n in (100, 500, 1000):
        sizes = []
        drive = SimpleNamespace(auth=SimpleNamespace(logged_in=True, email='A'))
        up = gdrive.Uploader(drive, workers=0)
        paths = [Path(_TMP) / f'{i}.bin' for i in range(n)]
        for p in paths:
            p.write_bytes(b'demo')
        with mock.patch.object(gdrive, '_save_queue', lambda items: sizes.append(len(items))):
            up.add_many((str(p), ['demo']) for p in paths)
            up.flush()
        assert sizes == [n], sizes
        print(f'加 {n} 个文件：存盘 {len(sizes)} 次，一共写了 {sum(sizes)} 条')


if __name__ == '__main__':
    if sys.argv[1:] == ['--memory']:
        measure_memory()
    elif sys.argv[1:] == ['--volume']:
        measure_volume()
    else:
        unittest.main()
