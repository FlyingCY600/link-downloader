"""发布前检查：不联网就能查的，一条命令全跑一遍，有一项不过就返回 1。

用法：.venv\\Scripts\\python.exe -X utf8 tools\\release_check.py [名字…] [--list] [--race] [--net] [--bare] [--no-ffmpeg]
  不写名字 = 全部；只跑几项就写名字，或者名字里的几个字（「go」= 名字里带 Go 的）。--list 看有哪些
  --race       Go 的测试加上竞争检查（PATH 里要有 gcc，慢几倍）
  --net        README 和使用文档里外面的网址也真的打开看
  --bare       装作没装 PySide6 这些，用到它们的测试跳过（GitHub 上的 Linux 用这个）
  --no-ffmpeg  没有 ffmpeg 文件夹，用到它的测试跳过（仅供本机缺工具时的部分检查）

每一项的完整输出在 %TEMP%\\vd_check\\ 里，一次一个文件夹，留最近 10 次的。
缺了要用的东西（ffmpeg、Go、Java、安卓 SDK、pyflakes……）算不过，不会悄悄跳过；测试没跑到最后就退出了也算不过。
以后加了新的检查，接进下面的 checks()，再写进 .github/workflows/ci.yml（GitHub 上的自动检查跑的也是这里的）。
安装包打好以后，用 pkg_check.py 查安装包。"""
import collections
import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOGS = os.path.join(tempfile.gettempdir(), 'vd_check', f'{time.strftime("%m%d-%H%M%S")}-{os.getpid()}')       # 两份一起跑，不会互相盖掉
TAGS = ['-tags', 'nowebtorrent,purego_utp,nosqlite']    # 和正式编译一样的标签
LIMIT = 30 * 60                                         # 一项最多跑几秒
FLAGS = {'--race': 'race', '--net': 'net', '--bare': 'bare', '--no-ffmpeg': 'no_ffmpeg'}       # 命令里的写法 → checks() 的参数
EARLY = re.compile(r'e: |.+ > .+ FAILED$|\s+(java\.lang\.AssertionError|org\.junit\.\w+): |\s*--- FAIL: |FAIL\t|panic: |\S+\.go:\d+:\d+: |(FAIL|ERROR): \w+ \(')
#                  不过的时候，真正的错写在很前面：Kotlin 编译错误、Gradle 的单元测试、Go 的测试、Python 的测试


# 必跑名单独立于 unittest 的收集结果。只认 addSuccess 报告的成功，改名或漏收也会报错。
REQUIRED = {
    'consistency': ['VersionTest.test_version_code_grows'],
    'core_offline': [
        *('SameNameTest.test_' + name for name in (
            'sequential', 'generic_same_filename', 'paused_first_finishes_last', 'playlet_outputs', 'failed_steps', 'failed_partial',
            'failed_retry_queue', 'failed_neighbors', 'competing_and_restart', 'replaced_before_publish',
            'retry_does_not_claim_neighbors', 'refresh_after_restart', 'burn_resumes_without_redownload',
            'cancel_danmaku', 'embedded_after_burn_restart', 'burned_group_after_restart', 'interrupted_cover', 'sidecars_and_backup')),
        'OriginalAudioTest.test_save', 'OriginalAudioTest.test_reject_unowned_video',
        'OriginalAudioTest.test_prefer_voice_and_show_transfer', 'OriginalAudioTest.test_unavailable',
    ],
}


def missing_tests(group, text):
    success = set(re.findall(r'^VD-OK ([\w.]+)$', text, re.M))
    return [case for case in REQUIRED[group] if case not in success]


def checks(race=False, net=False, bare=False, no_ffmpeg=False):
    """名字 → (命令, 在哪个文件夹里跑, 多加的环境变量)"""
    # VD_FULL：少装了东西的测试不许跳过；VD_WITHOUT：说好了没有的
    have = {'VD_BARE': '1'} if bare else {'VD_FULL': '1', **({'VD_WITHOUT': 'ffmpeg'} if no_ffmpeg else {})}

    def py(*a):
        return [sys.executable, '-X', 'utf8', *a], '.', {}

    def test(name, **env):
        # -v：日志里写着每个测试的名字，卡住了看得出是哪一个，跳过的写着为什么。
        # PYTHONUTF8=0：和装好的软件一样用系统的编码，读写文字忘了写编码才会露馅（英文的 Windows 写不进中文，GitHub 上的就是）
        options = {'PYTHONUTF8': '0', **(env or have)}
        if name == 'consistency' or (name == 'core_offline' and options.get('VD_FULL') and not no_ffmpeg):
            options['VD_REQUIRED'] = ' '.join(REQUIRED[name])
        return [sys.executable, f'tools/test_{name}.py', '-v'], '.', options

    def go(*a, **env):
        return ['go', a[0], *TAGS, *a[1:], './...'], 'pan', env

    def gradle(*a):         # --no-daemon：用完就退，不去碰别处正在用的；--continue：一样不过，后面的照样跑完
        exe = os.path.join(ROOT, 'android', 'gradlew')
        return ([*([exe + '.bat'] if os.name == 'nt' else ['sh', exe]), *a, '--continue', '--no-daemon', '--console=plain'], 'android',
                {'GRADLE_OPTS': '-Dstdout.encoding=UTF-8 -Dstderr.encoding=UTF-8', **java()})
    return {
        '两端一致性': test('consistency'),
        '没用到的变量和拼错的名字': py('-m', 'pyflakes', 'app', 'tools', 'android/app/src/main/python', 'main.py'),
        '不该公开的东西': py('tools/no_leak.py'),
        'README 和使用文档': py('tools/check_readme.py', *['--net'] * net),
        '按钮名': py('tools/check_labels.py'),
        '核心离线测试': test('core_offline'),
        '核心离线测试（像 GitHub 那样少装东西）': test('core_offline', VD_BARE='1'),
        '软件更新测试': test('app_update'),
        '审计用例': test('audit_281'),
        '内核接口和自动退回': test('kernel'),
        '主窗口冒烟测试': test('gui_smoke'),
        'Go 格式': py('tools/check_gofmt.py'),
        'Go vet': go('vet'),
        'Go vet（安卓）': go('vet', GOOS='android', GOARCH='arm64'),
        # -count=1：真的跑一遍，不拿上次的结果充数；-v：跳过了哪个、为什么，要这样才写出来
        'Go 测试': go('test', '-count=1', '-v', *['-race'] * race, **({'CGO_ENABLED': '1', 'CC': 'gcc'} if race else {})),
        '安卓编译、代码检查、单元测试': gradle(':app:compileDebugKotlin', ':app:lintDebug', ':app:testDebugUnitTest', '--rerun'),
    }


def java():
    """编译安卓要的 Java：自己设了 JAVA_HOME、PATH 里有 java 就用那个，不然用 Android Studio 自带的"""
    if not os.environ.get('JAVA_HOME') and not shutil.which('java') and os.name == 'nt':
        import winreg
        with contextlib.suppress(OSError), winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Android Studio') as k:
            return {'JAVA_HOME': os.path.join(winreg.QueryValueEx(k, 'Path')[0], 'jbr')}
    return {}


def environment(more):
    """代理去掉：测试用的是本机的假服务器，走代理就连不上了"""
    env = {k: v for k, v in os.environ.items() if not k.upper().endswith('_PROXY')}
    return {**env, 'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8', **more}


def reasons(whys):
    return '（' + '、'.join(f'{w} ×{n}' for w, n in collections.Counter(whys).most_common()) + '）' if whys else ''


def summary(text):
    """从输出里挑一句话"""
    broken = re.findall(r"^Execution failed for task '([^']+)'", text, re.M) or re.findall(r'^FAIL\t(\S+)', text, re.M)        # Gradle、Go 的
    if broken:
        return '没过的：' + '、'.join(dict.fromkeys(broken))
    tests = re.findall(r'^Ran (\d+) tests? in', text, re.M)
    lines = [x.strip() for x in text.splitlines() if x.strip() and not x.startswith('go: downloading')]
    if tests:
        end = next((x for x in reversed(lines) if re.match(r'(OK|FAILED)\b', x)), '没有跑完')
        skipped = re.search(r'skipped=(\d+)', end)
        if not skipped:
            return f'{tests[-1]} 个测试，{end}'
        why = reasons(re.findall(r"skipped '([^'\n]+)'", text))
        return f'{tests[-1]} 个测试，实际跑了 {int(tests[-1]) - int(skipped[1])} 个，跳过 {skipped[1]} 个{why}，{end}'
    packages = re.findall(r'^ok\s', text, re.M)
    if packages:                                            # Go 的
        ran, skipped = re.findall(r'^--- PASS: ', text, re.M), re.findall(r'(.*)\n--- SKIP: ', text)
        return (f'{len(packages)} 个包，实际跑了 {len(ran)} 个测试'
                + (f'，跳过 {len(skipped)} 个{reasons([re.sub(r"^ *[\w.]+:[0-9]+: ", "", x) for x in skipped])}' if skipped else ''))
    return lines[-1][:90] if lines else ''


def trouble(lines):
    """不过的时候先给人看的：真正的错往往写在很前面，再加上最后 25 行"""
    go = any(x.startswith('=== RUN') for x in lines)        # Go 的测试：最后那些都是过了的，不用看
    show, said = [], []
    for x in lines if go else lines[:-25]:
        if re.match(r'=== RUN +\w+$', x):
            said = []
        elif re.match(r'\s+\w+\.go:\d+: ', x):             # 一个测试说的话，它没过才拿出来
            said.append(x)
        elif EARLY.match(x):
            show, said = [*show, x, *said], []
    return show[:40] + lines[-25:] * (not go or not show)


def stop(p):
    """连它开的程序一起结束：Gradle、go test 都是再开别的程序干活，只结束它自己，那些会一直占着"""
    if os.name == 'nt':
        subprocess.run(['taskkill', '/T', '/F', '/PID', str(p.pid)], capture_output=True)
    else:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(p.pid, signal.SIGKILL)
    p.wait()


def run(name, cmd, folder, env):
    """返回 (过没过, 一句话, 日志)"""
    log, code, why = os.path.join(LOGS, re.sub(r'\W+', '_', name) + '.log'), 1, ''
    with open(log, 'wb') as f:                              # 写进文件，不接管道：有的工具会留下后台进程占着管道，永远读不完
        p = None
        try:
            p = subprocess.Popen(cmd, cwd=os.path.join(ROOT, folder), env=environment(env), stdin=subprocess.DEVNULL,
                                 stdout=f, stderr=subprocess.STDOUT, start_new_session=os.name != 'nt')
            code = p.wait(LIMIT)
        except FileNotFoundError:
            why = f'没有找到 {cmd[0]}：装好，把它的文件夹加到 PATH'
        except subprocess.TimeoutExpired:
            why = f'{LIMIT // 60} 分钟还没跑完，不等了'
        finally:                                            # 超时了，或者按了 Ctrl+C
            if p and p.poll() is None:
                stop(p)
        if why:
            f.seek(0, os.SEEK_END)
            f.write(f'\n{why}\n'.encode())
    with open(log, encoding='utf-8', errors='replace') as f:
        text = f.read()
    if code == 0 and cmd[1].startswith('tools/test_') and not finished(text):
        code, why = 1, '没有跑到最后就退出了（退出码是 0，可是没有说 OK）'
    if code == 0 and env.get('VD_REQUIRED'):
        group = os.path.basename(cmd[1]).removeprefix('test_').removesuffix('.py')
        missing = missing_tests(group, text)
        if missing:
            code, why = 1, '必跑测试未通过或未收集 ' + '、'.join(missing)
    return code == 0, why or summary(text), log


def finished(text):
    """unittest 真的跑到了最后，而且都过了。只看退出码不够：被测的代码自己结束了进程，后面的一条没跑，退出码也是 0"""
    return bool(re.search(r'^Ran \d+ tests? in [\d.]+s\n+OK\b', text, re.M))


def log_identity(path):
    with open(path, 'rb') as f:
        info = os.fstat(f.fileno())
        return [info.st_dev, info.st_ino, info.st_mtime_ns, hashlib.file_digest(f, 'sha256').hexdigest()]


def tidy(keep=10):
    """以前留下的日志只留最近几次的"""
    folder = os.path.dirname(LOGS)
    ready = []
    for name in os.listdir(folder):
        if not re.fullmatch(r'\d{4}-\d{6}-\d+', name):
            continue
        path = os.path.join(folder, name)
        # 只轮换本工具已经写完的目录。另一轮检查可能仍在跑，或刚刚完成清理。
        try:
            if (path != LOGS and not os.path.islink(path) and not os.path.isjunction(path)
                    and os.path.isfile(os.path.join(path, '.finished'))):
                ready.append((os.path.getmtime(path), path))
        except FileNotFoundError:
            continue
    for _, old in sorted(ready, reverse=True)[max(0, keep - 1):]:
        with contextlib.suppress(OSError, UnicodeError, json.JSONDecodeError):
            files = set(os.listdir(old))
            if '.finished' not in files or any(os.path.islink(os.path.join(old, f)) for f in files):
                continue
            with open(os.path.join(old, '.finished'), encoding='utf-8') as f:
                logs = json.load(f)
            if not isinstance(logs, dict) or files != set(logs) | {'.finished'}:
                continue
            # 即使名字全都一样，也可能有文件已被换掉。核完一整组再清理。
            if any(not name.endswith('.log') or not os.path.isfile(os.path.join(old, name))
                   or log_identity(os.path.join(old, name)) != saved for name, saved in logs.items()):
                continue
            for name in logs:
                os.remove(os.path.join(old, name))
            os.remove(os.path.join(old, '.finished'))
            os.rmdir(old)


def pick(words, names):
    """写了全名就是那一项；写几个字，名字里带这几个字的都算"""
    got = {w: [n for n in names if n.lower() == w.lower()] or [n for n in names if w.lower() in n.lower()] for w in words}
    return {n for ns in got.values() for n in ns}, [w for w, ns in got.items() if not ns]


def github(rows):
    """在 GitHub 上跑：结果写成一张表，放在那次运行的首页"""
    page = os.environ.get('GITHUB_STEP_SUMMARY')
    if page:
        with open(page, 'a', encoding='utf-8') as f:
            f.write('\n'.join(['| 检查 | | 结果 | 用时 |', '|---|---|---|---|',
                               *(f'| {name} | {"✅" if ok else "❌"} | {said.replace("|", "&#124;")} | {took:.0f} 秒 |' for name, ok, said, took in rows)]) + '\n')


def main():
    sys.stdout.reconfigure(errors='replace')                # 存进文件、接给别的程序时可能是 GBK，写不出来的表情换成问号，别半路停下
    args = sys.argv[1:]
    todo = checks(**{name: flag in args for flag, name in FLAGS.items()})
    if '--list' in args:
        return print('\n'.join(todo))
    words = [a for a in args if not a.startswith('--')]
    names, unknown = pick(words, todo)
    unknown += [a for a in args if a.startswith('--') and a not in FLAGS]
    if unknown:
        sys.exit(f'不认识：{"、".join(unknown)}。有这些：{"、".join(todo)}')
    todo = {n: c for n, c in todo.items() if n in names or not words}
    os.makedirs(LOGS)
    tidy()
    rows, logs, start = [], {}, time.monotonic()
    for name, (cmd, folder, env) in todo.items():
        print(f'{name} …', end=' ', flush=True)
        t = time.monotonic()
        ok, said, log = run(name, cmd, folder, env)
        logs[os.path.basename(log)] = log_identity(log)
        rows.append((name, ok, said, time.monotonic() - t))
        print(f'{"过" if ok else "不过！！"}  {said}（{rows[-1][3]:.0f} 秒）', flush=True)
        with open(log, encoding='utf-8', errors='replace') as f:
            lines = f.readlines()
        if not ok:
            print(''.join('    ' + x for x in trouble(lines)).rstrip() + f'\n    完整的输出：{log}', flush=True)
        if os.environ.get('GITHUB_ACTIONS'):                # 那台机器用完就没了，日志整份打出来，折着
            print('::group::完整的输出\n' + ''.join(lines).rstrip() + '\n::endgroup::', flush=True)
    github(rows)
    with open(os.path.join(LOGS, '.finished'), 'x', encoding='utf-8') as f:
        json.dump(logs, f)
    failed = [name for name, ok, *_ in rows if not ok]
    print(f'\n{len(todo)} 项，{len(todo) - len(failed)} 项过，用了 {(time.monotonic() - start) / 60:.1f} 分钟。日志在 {LOGS}')
    if failed:
        sys.exit('没过的：' + '、'.join(failed))


if __name__ == '__main__':
    main()
