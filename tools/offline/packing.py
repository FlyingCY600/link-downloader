"""只用临时目录和假产物，不借用真实的签名、旧包、个人数据。"""
import hashlib
import io
import json
import lzma
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import build_release as pack


class CheckLogsTest(unittest.TestCase):
    def test_keep_unfinished_and_unknown(self):
        import release_check as check
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            live = root / '1217-010001-200'
            mine = root / '1217-010002-201'
            old = root / '1217-010000-199'
            foreign = root / 'notes'
            other = root / '1217-010003-202'
            swapped = root / '1217-010004-203'
            for p in (old, live, foreign, mine, other, swapped):
                p.mkdir()
                (p / 'one.log').write_bytes(b'log')
            (other / 'user.log').write_bytes(b'keep')
            for p in (old, foreign, other, swapped):
                logs = {'one.log': check.log_identity(p / 'one.log')}
                (p / '.finished').write_text(json.dumps(logs), encoding='utf8')
            (swapped / 'one.log').write_bytes(b'new')
            with patch.object(check, 'LOGS', str(mine)):
                check.tidy(keep=1)
            self.assertFalse(old.exists())
            self.assertEqual((swapped / 'one.log').read_bytes(), b'new')
            self.assertEqual((other / 'user.log').read_bytes(), b'keep')
            for p in (live, foreign, mine, other):
                self.assertEqual((p / 'one.log').read_bytes(), b'log')

    def test_already_gone(self):
        import release_check as check
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(check, 'LOGS', str(root / 'live')), patch.object(
                    check.os, 'listdir', return_value=['1217-010002-201']):
                check.tidy()


class AndroidNoticeTest(unittest.TestCase):
    def test_jsr305_concurrent_credit(self):
        data = pack.notices.check_sources()
        if 'com.google.code.findbugs:jsr305:3.0.2' in data['android']['runtime']:
            text = (pack.notices.ROOT / 'notices/android.txt').read_text(encoding='utf-8')
            for item in ('GuardedBy', 'Immutable', 'NotThreadSafe', 'ThreadSafe',
                         'Copyright (c) 2005 Brian Goetz', 'creativecommons.org/licenses/by/2.5'):
                self.assertTrue(item in text, item)


class BuildReleaseTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = self.root = Path(folder.name)
        self.enterContext(patch.object(pack, 'ROOT', root))
        self.enterContext(patch.object(pack.sys, 'prefix', str(root / '.venv')))
        self.enterContext(patch.object(pack, 'installed', return_value={'a': '1'}))
        self.enterContext(patch.object(pack, 'head', return_value='a' * 40))
        self.enterContext(patch.object(pack, 'iscc', return_value=root / 'iscc.exe'))
        self.go = self.enterContext(patch.object(pack.shutil, 'which', return_value='go'))
        self.files = {
            'iscc.exe': 'ok', 'android/gradlew.bat': 'ok',
            '签名密钥/keystore.properties': 'storeFile=my.jks', '签名密钥/my.jks': 'ok',
            'pan/internal/provider/telegram/builtin/api.txt': 'api_id=12\napi_hash=' + 'b' * 32,
            'pan/bin/pan-engine.exe': 'old',
            'ffmpeg/ffmpeg.exe': 'exe', 'ffmpeg/ffprobe.exe': 'exe',
            'constraints.txt': 'a==1', 'requirements.txt': 'a==1',
            'tools/ffmpeg.json': json.dumps({'sha256': dict.fromkeys(
                ['ffmpeg.exe', 'ffprobe.exe'], hashlib.sha256(b'exe').hexdigest())}),
        }
        for path, data in self.files.items():
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_bytes(data.encode())
        self.keep = ['dist/installer/previous.zip', 'dist/链接解析下载器/config.json', 'build/任务一/我的文件.txt']
        for name in self.keep:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes(name.encode())

    def tearDown(self):
        for name in self.keep:
            self.assertEqual((self.root / name).read_bytes(), name.encode())

    def test_missing_or_invalid(self):
        pack.preflight()
        for name in self.files.keys() - {'pan/bin/pan-engine.exe'}:
            with self.subTest(name=name):
                path = self.root / name
                path.unlink()
                with self.assertRaises((OSError, ValueError)):
                    pack.preflight()
                path.write_bytes(self.files[name].encode())
        for name in ('ffmpeg/ffmpeg.exe', 'pan/internal/provider/telegram/builtin/api.txt',
                     'constraints.txt', 'requirements.txt'):
            with self.subTest(name=name):
                (self.root / name).write_bytes(b'a==2')
                with self.assertRaises(ValueError):
                    pack.preflight()
                (self.root / name).write_bytes(self.files[name].encode())
        self.go.return_value = None
        with self.assertRaisesRegex(ValueError, 'Go'):
            pack.preflight()  # 老引擎还在也不能用

    def test_dirty_and_bad_environment(self):
        with patch.object(pack.subprocess, 'check_output', return_value=b'?? untracked'), \
                patch.object(pack, 'head', self.actual_head):
            with self.assertRaises(ValueError):
                pack.preflight()
        with patch.object(pack, 'installed', return_value={'a': '1', 'extra': '2'}):
            with self.assertRaisesRegex(ValueError, 'extra'):
                pack.preflight()
        with patch.object(pack.sys, 'prefix', 'elsewhere'):
            with self.assertRaisesRegex(ValueError, 'venv'):
                pack.preflight()

    actual_head = staticmethod(pack.head)

    def test_no_output_on_failure(self):
        self.go.return_value = None
        with patch.object(pack.subprocess, 'run') as run, patch('builtins.print'):
            self.assertNotEqual(pack.main(), 0)
            run.assert_not_called()
        self.assertEqual(len(list((self.root / 'dist').iterdir())), 2)

    def test_compiler_failure_stops_before_zip_and_apk(self):
        def simulate(args, **kwargs):
            if 'PyInstaller' in args:
                folder = args[args.index('--distpath') + 1] / pack.FOLDER_NAME
                (folder / '_internal').mkdir(parents=True)
                (folder / '_internal/pan-engine.exe').write_bytes(b'engine')
                (folder / pack.EXE_NAME).write_bytes(b'exe')
            if args[0] == self.root / 'iscc.exe':
                raise subprocess.CalledProcessError(1, args)
        with patch.object(pack.subprocess, 'run', side_effect=simulate) as run, patch('builtins.print'), \
                patch.object(pack, 'make_zip') as make_zip:
            self.assertEqual(pack.main(), 1)
            self.assertEqual(run.call_count, 3)
            make_zip.assert_not_called()

    def test_manual_zip_cannot_overwrite_old_files(self):
        import make_portable_zip as mpz
        base = self.root / 'dist'
        app = base / mpz.FOLDER_NAME
        # 模拟检查通过，确保能走到写入前的同名检查。
        config = app / 'config.json'
        (app / mpz.EXE_NAME).write_bytes(b'app')
        program = base / 'installer' / 'LinkDownloader-1.2.3-windows.zip'
        temp = Path(str(program) + '.tmp')
        for path in [program, temp]:
            path.write_bytes(b'mine')
        with (
            patch.object(mpz, 'ROOT', str(self.root)),
            patch.object(mpz, 'version', return_value='1.2.3'),
            patch.object(mpz, 'find_personal', return_value=[]),
            patch.object(mpz.sys, 'argv', ['manual']),
            patch('builtins.print'),
        ):
            self.assertNotEqual(mpz.main(), 0)
        self.assertTrue(config.exists())
        for path in [program, temp]:
            self.assertEqual(path.read_bytes(), b'mine')

    def test_select_build_instead_of_old_dist(self):
        import make_portable_zip as mpz
        path = pack.new_output('a' * 40)
        with patch.object(mpz, 'ROOT', str(self.root)):
            for folder in [path, path / 'installer']:
                self.assertEqual(Path(mpz.output_root(['--dist', str(folder)])), path)
            with self.assertRaises(SystemExit):
                mpz.output_root([])

    def test_installer_notice_payload(self):
        path = self.root / 'installer.exe'
        copies = [(pack.notices.ROOT / 'notices' / (k + '.txt')).read_bytes() for k in ('windows', 'common')]
        for texts in (copies, copies[:1], [copies[0], copies[1][:-1]]):
            raw = lzma.compress(b'\n'.join(texts), format=lzma.FORMAT_RAW,
                                filters=[dict(id=lzma.FILTER_LZMA2, dict_size=8 << 20)])
            path.write_bytes(b'MZzlb\x1a\x16' + raw)
            if texts == copies:
                pack.notices.check_installer(path)
            else:
                with self.assertRaises(ValueError):
                    pack.notices.check_installer(path)

    def test_new_output_and_fresh_stamps(self):
        a, b = pack.new_output('a' * 40), pack.new_output('a' * 40)
        self.assertNotEqual(a, b)
        setup, portable, apk = pack.outputs(a, '1.2.3')
        lock = pack.notices.check_sources()
        # 只替换这个用例自制的小文件清单，仍用真实校验器检查压缩包。
        version = lock['android']['pythonVersion']
        minor = version.rsplit('.', 1)[0]
        lock['android']['nativeSha256'] = {
            f'lib/arm64-v8a/libpython{minor}.so': hashlib.sha256(b'\0' + version.encode() + b'\0').hexdigest(),
        }
        lock['windows']['nativeSha256'] = {f'ffmpeg/{tool}.exe': hashlib.sha256(b'data').hexdigest()
                                           for tool in ('ffmpeg', 'ffprobe')}
        self.enterContext(patch.object(pack.notices, 'check_sources', return_value=lock))
        for name in (setup, portable, apk):
            with self.subTest(name=name), patch.object(pack.notices, 'check_engine') as engine:
                def fake(stamp, complete=False, with_texts=True):
                    if name == setup:
                        setup.write_bytes(b'MZ' + pack.setup_stamp(stamp).encode('utf-16le')
                                          + (b'Inno Setup Setup Data' if complete else b''))
                    else:
                        with zipfile.ZipFile(name, 'w') as z:
                            member = 'assets' if name == apk else '链接解析下载器/_internal'
                            z.writestr(member + '/build-info.txt', stamp)
                            if complete and with_texts:
                                for key in ('common', 'android' if name == apk else 'windows'):
                                    file = pack.notices.ROOT / 'notices' / (key + '.txt')
                                    z.writestr(member + '/notices/' + file.name, file.read_bytes())
                            if complete and name == apk:
                                data = io.BytesIO()
                                with zipfile.ZipFile(data, 'w') as python:
                                    for module in lock['android']['python']:
                                        python.writestr(module.replace('==', '-') + '.dist-info/METADATA', b'data')
                                z.writestr('assets/chaquopy/requirements-common.imy', data.getvalue())
                                native = io.BytesIO()
                                with zipfile.ZipFile(native, 'w'):
                                    pass
                                z.writestr('assets/chaquopy/requirements-arm64-v8a.imy', native.getvalue())
                                z.writestr('assets/chaquopy/build.json', json.dumps({'python_version': minor}))
                                z.writestr(f'lib/arm64-v8a/libpython{minor}.so', b'\0' + version.encode() + b'\0')
                                for item in ['classes.dex', 'AndroidManifest.xml', 'META-INF/CERT.RSA',
                                             'lib/arm64-v8a/libpanengine.so']:
                                    z.writestr(item, b'data')
                            elif complete:
                                for item in ['LinkDownloader.exe', '_internal/pan-engine.exe',
                                             'ffmpeg/ffmpeg.exe', 'ffmpeg/ffprobe.exe']:
                                    z.writestr('链接解析下载器/' + item, b'data')
                current = 'a' * 40 + ' 2026-12-15T12:30:00Z aaaaaaaa-12345678'
                self.assertLessEqual(len(pack.FOLDER_NAME + ' ' + pack.setup_stamp(current)), 60)
                fake(current)
                with self.assertRaises(ValueError):
                    pack.verify(name, current)
                if name != setup:
                    fake(current, complete=True, with_texts=False)
                    with self.assertRaisesRegex(ValueError, 'notices/common.txt'):
                        pack.verify(name, current)
                fake(current, complete=True)
                pack.verify(name, current)
                if name != setup:
                    engine.assert_called_once()
                fake(current[:-1] + '9', complete=True)
                with self.assertRaises(ValueError):
                    pack.verify(name, current)
                name.unlink()
                with self.assertRaises((ValueError, OSError)):
                    pack.verify(name, current)
