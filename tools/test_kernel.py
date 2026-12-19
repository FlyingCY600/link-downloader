"""内核更新和补丁。不联网，单独进程验证第一次导入和自动退回。"""
import inspect
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from testkit import ROOT, sandbox

_BOX = sandbox()
from app import core_update as cu


class ContractTest(unittest.TestCase):
    """独立启动，在第一次打补丁前核对上游的接口和实际输出。"""
    def test_targets(self):
        from app import extractors
        for key in extractors.PATCHES:
            with self.subTest(key=key):
                extractors.check_patch(key)

    def test_messages(self):
        from app import core
        from yt_dlp import YoutubeDL
        from yt_dlp.extractor.bilibili import BilibiliBaseIE
        from yt_dlp.utils import RetryManager
        log = core._Logger()
        retries = []
        log.on_retry = lambda msg, n, total: retries.append((n, total))
        with YoutubeDL({'logger': log, 'quiet': True}, auto_init=False) as y:
            y.report_file_already_downloaded('a.mp4')
        self.assertTrue(log.already_downloaded)
        RetryManager.report_retry('timeout', 1, 4, info=log.debug, warn=log.warning, sleep_func=None, suffix='fragment 3')
        self.assertEqual(retries, [(1, 4)])
        src = inspect.getsource(BilibiliBaseIE)
        self.assertIn('Format(s) {missing_formats} are missing; you have to ', src)
        self.assertIn('become a premium member', src)


class UpdateTest(unittest.TestCase):
    def test_missing_version_does_not_import_before_check(self):
        """电脑设置页和后台检查都可能赶在预加载前。读取版本不能绕过更新包自检。"""
        with tempfile.TemporaryDirectory(dir=_BOX) as appdata:
            root = Path(appdata, 'VideoDownloader')
            pkg = root / 'core_update.next' / 'yt_dlp'
            pkg.mkdir(parents=True)
            (root / 'config.json').write_bytes(b'{}')
            (pkg / '__init__.py').write_bytes(
                b'from pathlib import Path\n(Path(__file__).parents[2] / "executed").touch()\n'
                b'raise RuntimeError("corrupt fixture")')
            version = pkg / 'version.py'
            version.write_bytes(b"__version__ = '2099.01.01'\n")
            cu._write_manifest(str(pkg.parent))
            version.unlink()
            code = """
from app import core_update as cu, core
assert cu.install_override()
assert cu.current_version(block=False) == cu.current_version() == '（加载中）'
core.preload()
assert not cu.override_active()
assert cu.current_version() not in ('2099.01.01', '未知', '（加载中）')
"""
            p = subprocess.run([sys.executable, '-B', '-c', code], cwd=ROOT, timeout=40,
                               env=dict(os.environ, APPDATA=appdata), capture_output=True)
            self.assertEqual(p.returncode, 0, p.stderr[-600:])
            self.assertFalse((root / 'executed').exists(), '查版本时已执行损坏的更新包')

    def test_broken_update(self):
        """文件哈希全对也可能不能用。不能把坏包的一部分和内置版混起来。"""
        for problem in ('raise RuntimeError("broken module")', 'class YoutubeDL: pass'):
            with self.subTest(problem=problem), tempfile.TemporaryDirectory(dir=_BOX) as appdata:
                root = Path(appdata, 'VideoDownloader')
                root.mkdir()
                (root / 'config.json').write_bytes(b'{}')
                neighbor = root / 'core_update.mine'
                neighbor.write_bytes(b'mine')
                for folder in ('core_update', 'core_update.next'):
                    pkg = root / folder / 'yt_dlp'
                    pkg.mkdir(parents=True)
                    (pkg / '__init__.py').write_text(problem, encoding='utf-8')
                    (pkg / 'version.py').write_text("__version__ = '2099.01.01'\n", encoding='utf-8')
                    cu._write_manifest(str(pkg.parent))
                original = (root / 'core_update' / 'versions.json').read_bytes()
                code = """
from app import core_update as cu, core
cu.install_override()
core.preload()
with core.new_ydl({'quiet': True}) as y:
    assert y.get_info_extractor('Generic')
assert not cu.override_active()
assert cu.current_version() != '2099.01.01'
"""
                p = subprocess.run([sys.executable, '-c', code], cwd=ROOT, timeout=40,
                                   env=dict(os.environ, APPDATA=appdata), capture_output=True)
                self.assertEqual(p.returncode, 0, p.stderr[-600:])
                self.assertEqual(neighbor.read_bytes(), b'mine')
                self.assertEqual((root / 'core_update.prev' / 'versions.json').read_bytes(), original)

    def test_usable_update(self):
        import importlib.util
        with tempfile.TemporaryDirectory(dir=_BOX) as appdata:
            root = Path(appdata, 'VideoDownloader')
            root.mkdir()
            (root / 'config.json').write_bytes(b'{}')
            folder = root / 'core_update.next'
            source = Path(importlib.util.find_spec('yt_dlp').origin).parent
            shutil.copytree(source, folder / 'yt_dlp', ignore=shutil.ignore_patterns('__pycache__'))
            (folder / 'yt_dlp' / 'version.py').write_text(
                (folder / 'yt_dlp' / 'version.py').read_text(encoding='utf-8') + "\n__version__ = '2099.01.01'\n", encoding='utf-8')
            cu._write_manifest(str(folder))
            code = """
from app import core_update as cu, core
import os
from unittest.mock import patch
rename = os.rename
pending = [True]
def busy(src, dest):
    if src == cu.PENDING_DIR and pending:
        pending.clear()
        raise PermissionError('temporarily busy')
    return rename(src, dest)
with patch('os.rename', busy), patch('os.replace', busy):
    assert cu.install_override()
core.preload()
assert cu.override_active(), core.startup_log
assert cu.current_version() == '2099.01.01'
with core.new_ydl({'quiet': True}) as y:
    assert y.get_info_extractor('Generic')
"""
            p = subprocess.run([sys.executable, '-c', code], cwd=ROOT, timeout=60,
                               env=dict(os.environ, APPDATA=appdata), capture_output=True)
            self.assertEqual(p.returncode, 0, p.stderr[-600:])

    def test_bad_manifest(self):
        with tempfile.TemporaryDirectory(dir=_BOX) as folder, mock.patch.object(cu, 'OVERRIDE_DIR', folder), \
                mock.patch.object(cu, '_verify_result', None), mock.patch.object(cu, 'override_active', return_value=True):
            Path(folder, 'versions.json').write_text(json.dumps(['not an object']), encoding='utf-8')
            self.assertFalse(cu.verify_override())

    def test_plain_downloader_never_finishes_sparse_file(self):
        """补丁对不上时，普通下载器遇到 416 会误以为预分配的文件已经完整。"""
        code = r"""
import importlib, io, json, sys
from pathlib import Path
from types import SimpleNamespace
from app import core
from yt_dlp.downloader.http import HttpFD
from yt_dlp.networking import Response
from yt_dlp.networking.exceptions import HTTPError
module = importlib.import_module('yt_dlp.YoutubeDL')
original = module.get_suitable_downloader
def changed(info_dict, params=None, default=HttpFD, protocol=None, to_stdout=False, extra=None):
    return original(info_dict, params, default, protocol, to_stdout)
module.get_suitable_downloader = changed
root = Path(sys.argv[1])
target = str(root / 'movie.mp4')
user = root / 'movie.mp4.part'
user.write_bytes(b'mine')
info = dict(id='id', title='movie', ext='mp4', format_id='1', protocol='https',
            url='https://example.invalid/movie.mp4', http_headers={})
data = b'z' * 2048
partial = data[:512] + bytes(1536)
calls = []
def reply(req):
    calls.append(req.headers.get('Range'))
    if calls == ['bytes=2048-']:
        raise HTTPError(Response(io.BytesIO(), info['url'], {}, status=416))
    return Response(io.BytesIO(data), info['url'], {'Content-Length': '2048'})
with core.new_ydl(dict(quiet=True, cachedir=False, continuedl=True, vd_connections=8, noprogress=True)) as y:
    from app.task_files import TaskFiles
    old, other = TaskFiles(root), TaskFiles(root)
    dest = old.temp(target)
    sibling = Path(other.temp(target) + '.part')
    sibling.write_bytes(b'other')
    part = Path(dest + '.part')
    part.write_bytes(partial)
    state = Path(dest + '.part.vdstate')
    state.write_text(json.dumps(dict(version=1, total=2048, segments=[[0,2048,512]],
                                     etag='', digest='', resource=[None,'id','1'])))
    old.collect()
    restored = TaskFiles(root)
    restored.restore(old.dump())
    restored.watch(y, SimpleNamespace(live=False))
    y.urlopen = reply
    name = y.get_output_path('temp', target)
    assert y.dl(name, info)[0]
    got = Path(name).read_bytes()
    assert got == data, got.count(bytes(1))
    assert user.read_bytes() == b'mine' and sibling.read_bytes() == b'other'
    assert any(p.read_bytes() == partial for p in part.parent.glob('movie.mp4.part*'))
    from app import fastdl, fastfd
    module.get_suitable_downloader = original
    fastfd.install()
    assert fastfd.can_resume(info, y.params)
    module.get_suitable_downloader = changed
    # 临时目录选好之后，用户又放进去同名文件。不能挪走它或误认它是成品。
    single = restored.temp(str(root / 'another.mp4'))
    changed_part = Path(single + '.part')
    changed_part.write_bytes(partial)
    Path(single + '.part.vdstate').write_bytes(b'{}')
    restored.collect()
    changed_part.rename(single + '.saved')
    changed_part.write_bytes(b'user')
    try:
        y.dl(single, info)
    except fastdl.DownloadFailed:
        pass
    else:
        raise AssertionError('未拒绝替换件')
    assert changed_part.read_bytes() == b'user'
    assert Path(single + '.saved').read_bytes() == partial
"""
        with tempfile.TemporaryDirectory(dir=_BOX) as folder:
            p = subprocess.run([sys.executable, '-c', code, folder], cwd=ROOT, timeout=40, capture_output=True)
            self.assertEqual(p.returncode, 0, p.stderr[-600:])

    def test_optional_patch(self):
        code = """
import logging
from unittest.mock import patch
from app import core, extractors
from yt_dlp.extractor.bilibili import BilibiliBaseIE
from yt_dlp.downloader.fragment import FragmentFD
from yt_dlp.downloader.hls import HlsFD
from yt_dlp.downloader.external import FFmpegFD
from app import ffdl
logging.basicConfig(level=logging.WARNING)
old = HlsFD.can_download
del BilibiliBaseIE.extract_formats
del FragmentFD._write_ytdl_file
del FFmpegFD._call_downloader
with patch.object(extractors, '_patch_instagram', side_effect=RuntimeError('broken patch')) as f:
    for i in range(2):
        with core.new_ydl({'quiet':True}) as y:
            assert y.get_info_extractor('Generic')
    assert f.call_count == 1
assert HlsFD.can_download is not old
ffdl.install()
"""
        p = subprocess.run([sys.executable, '-c', code], cwd=ROOT, timeout=40, capture_output=True)
        self.assertEqual(p.returncode, 0, p.stderr[-600:])
        for name in (b'extract_formats', b'_write_ytdl_file', b'_call_downloader', b'broken patch'):
            self.assertIn(name, p.stderr)


if __name__ == '__main__':
    unittest.main()
