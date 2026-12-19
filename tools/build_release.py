"""Windows 一键打三个包。所有产物在同一份全新目录，构建失败时保留现场。"""
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
import zipfile

from make_portable_zip import EXE_NAME, FOLDER_NAME, find_personal, make_zip, version
from release_check import java
import notices

ROOT = Path(__file__).resolve().parents[1]


def require(path):
    if not path.is_file() or not path.stat().st_size:
        raise ValueError(f'缺少文件或文件为空：{path}')
    return path


def head():
    def git(*args):
        return subprocess.check_output(['git', *args], cwd=ROOT).strip()
    if git('status', '--porcelain', '--untracked-files=all'):
        raise ValueError('工作区有未提交的改动，请先检查 git status')
    return git('rev-parse', 'HEAD').decode('ascii')


def iscc():
    for folder in ('LOCALAPPDATA', 'ProgramFiles(x86)', 'ProgramFiles'):
        if os.getenv(folder):
            base = Path(os.environ[folder])
            path = (base / 'Programs' if folder == 'LOCALAPPDATA' else base) / 'Inno Setup 6/ISCC.exe'
            if path.is_file():
                return path
    if exe := shutil.which('ISCC.exe'):
        return Path(exe)
    raise ValueError('找不到 Inno Setup 6')


def canonical(name):
    return re.sub('[-_.]+', '-', name.lower())


def installed():
    return {canonical(d.name): d.version for d in importlib.metadata.distributions() if d.name.lower() != 'pip'}


def pins(path):
    data = {}
    for line in require(path).read_text('utf-8').splitlines():
        item = line.partition('#')[0].strip()
        if item:
            m = re.fullmatch(r'([\w.-]+)(?:\[[^]]+\])?==(\S+)', item)
            if not m or canonical(m[1]) in data:
                raise ValueError(f'版本未锁定或重复：{path.name}')
            data[canonical(m[1])] = m[2]
    return data


def preflight():
    commit = head()
    if Path(sys.prefix).resolve() != (ROOT / '.venv').resolve():
        raise ValueError('请用项目 .venv 里的 Python 打包')
    want, direct, got = pins(ROOT / 'constraints.txt'), pins(ROOT / 'requirements.txt'), installed()
    bad = [p for p in want.keys() | got.keys() | direct.keys()
           if want.get(p) != got.get(p) or p in direct and direct[p] != want.get(p)]
    if bad:
        raise ValueError('依赖和锁定版本不同，请核对 .venv、requirements.txt 和 constraints.txt：' + '、'.join(sorted(bad)))
    if not shutil.which('go'):
        raise ValueError('找不到 Go，不能沿用旧引擎')
    notices.check_sources()
    compiler = require(iscc())
    require(ROOT / 'android/gradlew.bat')
    props = require(ROOT / '签名密钥/keystore.properties')
    key = re.search(r'^storeFile\s*=\s*(.+)$', props.read_text('utf-8'), re.M)
    if not key:
        raise ValueError('签名配置里没有 storeFile')
    require(props.parent / key[1].strip())
    api = require(ROOT / 'pan/internal/provider/telegram/builtin/api.txt').read_text('utf-8')
    values = {k.strip().lower(): v.strip() for k, _, v in (line.partition('=') for line in api.splitlines())}
    if not re.fullmatch(r'[1-9]\d*', values.get('api_id', '')) or not re.fullmatch(r'[\da-fA-F]{32}', values.get('api_hash', '')):
        raise ValueError('Telegram 的 api.txt 不完整')
    files = json.loads((ROOT / 'tools/ffmpeg.json').read_text('utf-8'))['sha256']
    if not {'ffmpeg.exe', 'ffprobe.exe'} <= files.keys():
        raise ValueError('ffmpeg 清单不完整')
    for name, expected in files.items():
        with require(ROOT / 'ffmpeg' / name).open('rb') as f:
            if hashlib.file_digest(f, 'sha256').hexdigest() != expected:
                raise ValueError(f'ffmpeg 文件和锁定版本不同：{name}')
    return commit, compiler, files


def new_output(commit):
    dist = ROOT / 'dist'
    dist.mkdir(exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix=commit[:8] + '-', dir=dist))
    (out / 'installer').mkdir()
    return out


def outputs(out, ver):
    return tuple(out / 'installer' / f'LinkDownloader-{ver}-{suffix}'
                 for suffix in ('windows-setup.exe', 'windows.zip', 'android.apk'))


def setup_stamp(stamp):
    # Inno 的文件描述最多 60 字，给应用名留出位置。完整提交号随 _internal 一起装入。
    commit, _, rest = stamp.partition(' ')
    return (commit[:12] + ' ' + rest).rstrip()


def verify(path, stamp):
    """复制旧包也会刷新文件时间，直接核对编进安装包和两个压缩包的本次标记。"""
    require(path)
    if path.suffix == '.exe':
        # Inno 的版本资源在开头的 PE 里，后面是压缩的安装文件。
        with path.open('rb') as f:
            data = f.read(4 * 1024 * 1024)
        ok = (data.startswith(b'MZ') and b'Inno Setup Setup Data' in data
              and setup_stamp(stamp).encode('utf-16le') in data)
    else:
        folder = 'assets' if path.suffix == '.apk' else f'{FOLDER_NAME}/_internal'
        with zipfile.ZipFile(path) as z:
            sizes = {f.filename: f.file_size for f in z.infolist()}
            marker = f'{folder}/build-info.txt'
            if path.suffix == '.apk':
                required = ['AndroidManifest.xml', 'classes.dex', 'lib/arm64-v8a/libpanengine.so']
                # 本项目正式包同时签 v1 和 v2，此处检查签名文件，证书仍由 apksigner 再验。
                if not any(re.fullmatch(r'META-INF/[^/]+\.(RSA|EC|DSA)', n) and size for n, size in sizes.items()):
                    raise ValueError('APK 缺少签名文件')
            else:
                required = [f'{FOLDER_NAME}/{n}' for n in
                            (EXE_NAME, '_internal/pan-engine.exe', 'ffmpeg/ffmpeg.exe', 'ffmpeg/ffprobe.exe')]
            if not all(sizes.get(n) for n in [marker, *required]) or z.testzip() is not None:
                raise ValueError(f'文件不完整：{path.name}')
            ok = z.read(marker) == stamp.encode('ascii')
        notices.check_archive(path)
    if not ok:
        raise ValueError(f'不是本次的打包产物：{path.name}')


def build(work, out, stamp, compiler, files):
    setup, portable, apk = outputs(out, version())
    assets = work / 'assets'
    assets.mkdir()
    (assets / 'build-info.txt').write_bytes(stamp.encode('ascii'))
    subprocess.run(['go', 'build', '-buildvcs=true', '-tags', 'nowebtorrent,purego_utp,nosqlite', '-trimpath',
                    '-ldflags', '-s -w', '-o', work / 'pan-engine.exe', './cmd/pan-engine'], cwd=ROOT / 'pan', check=True)
    subprocess.run([sys.executable, '-m', 'PyInstaller', 'build.spec', '--distpath', out, '--workpath', work / 'pyi'],
                   cwd=ROOT, env={**os.environ, 'LD_BUILD': str(work)}, check=True)
    folder = out / FOLDER_NAME
    require(folder / EXE_NAME)
    require(folder / '_internal/pan-engine.exe')
    (folder / 'ffmpeg').mkdir()
    for name in files:
        shutil.copyfile(ROOT / 'ffmpeg' / name, folder / 'ffmpeg' / name)
    if find_personal(folder):
        raise ValueError('发现个人数据，停止打包')
    subprocess.run([compiler, '/Q', f'/DAppVersion={version()}', f'/DSrcDir={folder}', f'/DBuildStamp={setup_stamp(stamp)}',
                    f'/O{setup.parent}', 'installer.iss'], cwd=ROOT, check=True)
    verify(setup, stamp)
    notices.check_installer(setup)
    make_zip(str(folder), str(portable))
    verify(portable, stamp)
    subprocess.run([ROOT / 'android/gradlew.bat', ':app:assembleRelease', '--no-daemon', '--console=plain',
                    f'-PldReleaseDir={work}'], cwd=ROOT / 'android', env={**os.environ, **java()}, check=True)
    shutil.copyfile(work / 'apk/outputs/apk/release/app-release.apk', apk)
    for path in (setup, portable, apk):
        verify(path, stamp)


def main():
    try:
        commit, compiler, files = preflight()
        out = new_output(commit)
        stamp = f'{commit} {datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ} {out.name}'
        print(f'开始打包 {stamp}', flush=True)
        (ROOT / 'build').mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=ROOT / 'build') as work:
            build(Path(work), out, stamp, compiler, files)
        if head() != commit:
            raise ValueError('打包期间提交号发生变化')
        print('三个包已核对：', out / 'installer')
        return 0
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError, zipfile.BadZipFile) as e:
        print('打包失败：', e, file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
