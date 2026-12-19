"""核对随包的离线许可。清单是人工复核过的快照，依赖变化后不能自动接受新清单。"""
import hashlib
import importlib.metadata
import io
import json
import lzma
from pathlib import Path
import subprocess
import sys
import tempfile
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]


def compare(name, expected, actual):
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    if missing or extra:
        raise ValueError(f'{name} 已变化，请复查随包许可。减少 {missing}，新增 {extra}')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def normalized(data):
    return data.decode('utf-8').replace('\r\n', '\n').encode('utf-8')


def inputs(root):
    for name in ('LICENSE', 'app/fonts/OFL.txt', 'android/app/src/main/assets/licenses/fonts-OFL.txt',
                 'pan/go.mod', 'tools/ffmpeg.json', 'requirements.txt', 'constraints.txt'):
        yield name, digest(normalized((root / name).read_bytes()))
    lines = []
    for name in ('android/build.gradle.kts', 'android/app/build.gradle.kts'):
        for raw in (root / name).read_text(encoding='utf-8').splitlines():
            line = raw.strip()
            if line.startswith(('implementation(', 'install(', 'val media3 ', 'val composeBom ',
                                'val ytDlp', 'val goTags ', 'id("com.chaquo.python")', 'version = "', 'abiFilters ')):
                lines.append(line)
    yield 'android', digest('\n'.join(sorted(lines)).encode('utf-8'))


def check_texts(folder):
    data = json.loads((folder / 'manifest.json').read_text(encoding='utf-8'))
    for key in ('common', 'windows', 'android'):
        path = folder / (key + '.txt')
        if not path.is_file() or digest(normalized(path.read_bytes())) != data['sha256'][key]:
            raise ValueError(f'随包许可缺失或内容已变化，需重新核对 {path.name}')
    return data


def check_sources(root=ROOT):
    data = check_texts(root / 'notices')
    compare('构建依赖', data['inputs'].items(), dict(inputs(root)).items())
    for platform in ('windows', 'android'):
        text = '\n'.join((root / 'notices' / (name + '.txt')).read_text(encoding='utf-8')
                         for name in ('common', platform))
        for key in ('go', 'python', 'runtime'):
            for name in data[platform][key]:
                if name not in text:
                    raise ValueError(f'{platform} 清单里找不到 {name}')
        for name in ('LICENSE', 'app/fonts/OFL.txt'):
            if (root / name).read_text(encoding='utf-8').strip() not in text:
                raise ValueError(f'缺原文 {name}')
    return data


def check_engine(path, target, lock):
    lines = subprocess.check_output(['go', 'version', '-m', str(path)]).decode('utf-8').splitlines()
    compare(target + ' 引擎', lock['go'], [s[1] + '@' + s[2] for line in lines
                                           if (s := line.split()) and s[0] == 'dep'])
    if lines[0].split()[-1] != lock['compiler']:
        raise ValueError('引擎编译器版本有变化，请核对 Go 运行库许可')


def package_roots(entries):
    # PyInstaller 实际收进的包及 setuptools 内嵌的包。不按开发环境的 pip freeze 推测。
    names = set()
    for _, source, *_ in entries:
        path = str(source).replace('\\', '/')
        if '/site-packages/' not in path:
            continue
        parts = path.split('/site-packages/')[-1].split('/')
        names.add(parts[0])
        if parts[:2] == ['setuptools', '_vendor']:
            names.add('/'.join(parts[:4 if parts[2] == 'jaraco' else 3]))
    return sorted(names)


def check_analysis(entries, engine):
    lock = check_sources()['windows']
    compare('电脑包', lock['modules'], package_roots(entries))
    for spec in lock['python']:
        name, version = spec.split('==')
        if importlib.metadata.version(name) != version:
            raise ValueError(f'打包环境中的 {name} 版本有变化')
    if sys.version.split()[0] != lock['pythonVersion']:
        raise ValueError('Python 版本有变化，请核对许可')
    check_engine(engine, 'Windows', lock)


def check_installer(path):
    """只读核对当前 installer.iss 的 Inno 6 固实 LZMA2 数据。格式变化时停下复核。"""
    expected = [(ROOT / 'notices' / (name + '.txt')).read_bytes() for name in ('windows', 'common')]
    overlap = max(map(len, expected))
    with path.open('rb') as f:
        header = f.read(4 << 20)
        pos = header.find(b'zlb\x1a')
        if pos < 0 or pos + 5 > len(header) or header[pos + 4] > 32:
            raise ValueError('无法识别安装包的 LZMA2 数据段')
        prop = header[pos + 4]
        size = (2 | (prop & 1)) << ((prop >> 1) + 11)
        stream = lzma.LZMADecompressor(format=lzma.FORMAT_RAW, filters=[dict(id=lzma.FILTER_LZMA2, dict_size=size)])
        f.seek(pos + 5)
        tail = b''
        remaining = 1 << 30
        while not stream.eof and remaining:
            block = f.read(1 << 20) if stream.needs_input else b''
            if stream.needs_input and not block:
                break
            try:
                chunk = stream.decompress(block, max_length=min(4 << 20, remaining))
            except lzma.LZMAError as exc:
                raise ValueError('安装包压缩格式变化或压缩数据损坏') from exc
            remaining -= len(chunk)
            if expected:
                data = tail + chunk
                expected = [raw for raw in expected if raw not in data]
                tail = data[-overlap:]
        if expected or not stream.eof:
            raise ValueError('安装包内未检出完整的随包许可，或固实压缩数据不完整')


def check_native(archive, platform, expected):
    """只把第三方二进制与已核对的清单比对。每次重编的程序和引擎另查。"""
    mobile = platform == 'android'
    root = '' if mobile else '链接解析下载器/'
    generated = ({'lib/arm64-v8a/libpanengine.so'} if mobile else
                 {'LinkDownloader.exe', '_internal/pan-engine.exe'})
    actual = {}

    def scan(files, parent=''):
        seen = set()
        for entry in files.infolist():
            name = entry.filename
            if name in seen:
                raise ValueError(f'压缩包有重名文件 {name}')
            seen.add(name)
            if mobile and not parent and name.lower().endswith('.imy'):
                with ZipFile(io.BytesIO(files.read(entry))) as inner:
                    scan(inner, name + '!/')
            if not name.lower().endswith(('.dll', '.pyd', '.so', '.exe')):
                continue
            if not name.startswith(root) or '!' in name:
                raise ValueError(f'原生文件位置异常 {name}')
            key = parent + name[len(root):]
            if key not in generated:
                with files.open(entry) as stream:
                    actual[key] = hashlib.file_digest(stream, 'sha256').hexdigest()

    scan(archive)
    compare(platform + ' 随包原生文件', expected.items(), actual.items())


def check_archive(path, data=None):
    data = data or check_sources()
    mobile = path.suffix == '.apk'
    platform = 'android' if mobile else 'windows'
    prefix = 'assets/' if mobile else '链接解析下载器/_internal/'
    with ZipFile(path) as archive:
        for key in ('common', platform):
            name = prefix + 'notices/' + key + '.txt'
            if name not in archive.namelist() or digest(normalized(archive.read(name))) != data['sha256'][key]:
                raise ValueError(f'{path.name} 缺少或损坏 {name}')
        if mobile:
            version = data[platform]['pythonVersion']
            abi = 'arm64-v8a'
            major_minor = version.rsplit('.', 1)[0]
            config = json.loads(archive.read('assets/chaquopy/build.json'))
            runtime = f'lib/{abi}/libpython{major_minor}.so'
            if (config.get('python_version') != major_minor or runtime not in archive.namelist()
                    or b'\0' + version.encode() + b'\0' not in archive.read(runtime)):
                raise ValueError('安卓 Python 运行库版本有变化，请核对随包声明')
            parts = [p for p in archive.namelist() if p.startswith('assets/chaquopy/requirements-') and p.endswith('.imy')]
            native = f'assets/chaquopy/requirements-{abi}.imy'
            compare('安卓 Python 架构包', ['assets/chaquopy/requirements-common.imy', native], parts)
            with ZipFile(io.BytesIO(archive.read(native))) as packages:
                # 当前八项依赖都在公共包内，加入原生包后需要人工核对并更新清单。
                compare('安卓 Python 分架构内容', [], packages.namelist())
            with ZipFile(io.BytesIO(archive.read('assets/chaquopy/requirements-common.imy'))) as packages:
                shipped = [k.split('.dist-info/')[0].replace('-', '==') for k in packages.namelist()
                           if k.endswith('.dist-info/METADATA')]
            compare('安卓 Python', data[platform]['python'], shipped)
        check_native(archive, platform, data[platform]['nativeSha256'])
        with tempfile.TemporaryDirectory() as folder:
            engine = Path(folder) / ('libpanengine.so' if mobile else 'pan-engine.exe')
            engine.write_bytes(archive.read('lib/arm64-v8a/libpanengine.so' if mobile else prefix + 'pan-engine.exe'))
            check_engine(engine, platform, data[platform])


if __name__ == '__main__':
    manifest = check_sources()
    for file in sys.argv[1:]:
        if Path(file).suffix.lower() == '.exe':
            check_installer(Path(file))
        else:
            check_archive(Path(file), manifest)
    print('两端许可文本和依赖清单核对通过')
