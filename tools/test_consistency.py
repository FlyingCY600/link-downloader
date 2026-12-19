"""两端、几种语言之间约好的东西对不对得上。不联网、不编译、不用手机，几秒钟跑完。

- 版本号：电脑版、手机版、发布说明是不是同一版；两端锁的解析内核一样不一样、和装着的一样不一样；
- 手机版 Kotlin 按名字叫 Python（callAttr）、Python 按名字叫 Kotlin 的回调：名字在不在、参数个数对不对。
  写错了编译不会报，运行到那一步才出错，有的还被当成「进度显示失败」悄悄跳过；
- 两端发给网盘引擎的请求、认得的事件，和 pan/cmd/pan-engine/main.go 对不对得上；
- 手机版带的 app/*.py 够不够（build.gradle.kts 的同步名单），函数里面的 import 也查；
- 两端各写了一份的规则（哪些链接交给网盘引擎、Telegram）是不是一字不差；
- 软件里读写文字的地方都写了编码。

运行：.venv\\Scripts\\python.exe tools\\test_consistency.py [类名]
"""
import ast
import glob
import importlib.metadata
import json
import os
import re
import subprocess
import sys
import unittest

from kt_reader import Kt
from testkit import BRIDGE, ROOT, sandbox

sys.path.insert(0, ROOT)
APP = os.path.join(ROOT, 'app')
KOTLIN = os.path.join(ROOT, 'android', 'app', 'src', 'main', 'java', 'com', 'videodl', 'app')
GRADLE = os.path.join(ROOT, 'android', 'app', 'build.gradle.kts')
ENGINE = os.path.join(ROOT, 'pan', 'cmd', 'pan-engine', 'main.go')


def read(*path):
    with open(os.path.join(*path), encoding='utf-8') as f:
        return f.read()


def sources(folder, ext):
    return {os.path.relpath(p, folder).replace('\\', '/'): read(p)
            for p in sorted(glob.glob(os.path.join(folder, '**', '*' + ext), recursive=True))}


def report(test, bad):
    """有对不上的就不过，一行一个全列出来"""
    if bad:
        test.fail('对不上：\n  ' + '\n  '.join(bad))


def one(pattern, text, what):
    """正好找到一处，返回括号里的；一处都没有、或者有好几处，说明写法变了，这里的测试要跟着改"""
    got = re.findall(pattern, text, re.M)
    if len(got) != 1:
        raise AssertionError(f'{what}：应该正好有一处，找到 {len(got)} 处')
    return got[0]


# ---------------------------------------------------------------- 手机版：Kotlin ↔ Python

def text_of(arg):
    """参数是写死的字符串：返回里面的字；「if (…) "a" else "b"」返回两个；不是就返回空的"""
    return re.findall(r'"(\w+)"', arg)


def functions(src):
    """Python 文件最外层的函数：{名字: 能接受的参数个数}"""
    out = {}
    for f in ast.parse(src).body:
        if isinstance(f, ast.FunctionDef):
            n = len(f.args.posonlyargs + f.args.args)
            out[f.name] = range(n - len(f.args.defaults), 1000 if f.args.vararg else n + 1)
    return out


MODULE = r'val (\w+) by lazy \{\s*(?:check\(PyBridge\.initialized\) \{ AppInit\.ERROR \}\s*)?Python\.getInstance\(\)\.getModule\("(\w+)"\)'
CALL = r'(?<![\w.])(\w+)\.callAttr'


def bridge_api(files):
    """按门面里的实际转发关系找实现，同时让回调检查能看到实现里的调用。"""
    source = files['android_bridge']
    parts, exports = {}, []
    for node in ast.parse(source).body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith('bridge_'):
                    parts[alias.asname or alias.name] = {f.name: f for f in ast.parse(files[alias.name]).body
                                                       if isinstance(f, (ast.FunctionDef, ast.ClassDef))}
        if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Attribute)
                and isinstance(node.value.value, ast.Name) and node.value.value.id in parts):
            target = parts[node.value.value.id].get(node.value.attr)
            if target:
                target.name = node.targets[0].id
                exports.append(ast.unparse(target))
    return '\n'.join([source, *exports])


def bridge_modules(kt):
    where = dict(re.findall(MODULE, kt.text))
    # 初始化用原模块，其余操作要等登录加密就绪，两个名字指向同一个 Python 文件。
    for name, raw in re.findall(r'val (\w+) get\(\) = if \(initialized\) (\w+) else error\(AppInit\.ERROR\)', kt.text):
        if raw in where:
            where[name] = where[raw]
    return where


def bridge_problems(kotlin, bridges):
    """Kotlin 里每个 callAttr("名字", …)：桥（android_bridge.py、cloud_bridge.py）里有没有、参数个数对不对。返回 (查了几处, 问题)"""
    bad, n = [], 0
    for file, src in kotlin.items():
        kt = Kt(src)
        where = bridge_modules(kt)
        calls = list(kt.calls(CALL))
        seen = {m.end() for m, _args in calls} | {m.end() for m in re.finditer(MODULE, kt.text)}
        bad += [f'{file}:{kt.line(m)} 这样叫 Python 这里认不出来，查不到名字对不对。写成 module.callAttr("名字", …)'
                for m in re.finditer(r'\bcallAttr\w*\s*\(?|\bgetModule\("\w*"\)', kt.text) if m.end() not in seen and kt.code[m.start()] != ' ']
        for m, args in calls:
            n += 1
            at = f'{file}:{kt.line(m)}'
            funcs, name = bridges.get(where.get(m.group(1))), text_of(args[0])
            if funcs is None:
                bad.append(f'{at} 看不出 {m.group(1)} 是哪个 Python 文件')
            elif len(name) != 1:
                bad.append(f'{at} 函数名要直接写出来：{args[0]}')
            elif name[0] not in funcs:
                bad.append(f'{at} {where[m.group(1)]}.py 里没有 {name[0]}')
            elif len(args) - 1 not in funcs[name[0]]:
                bad.append(f'{at} {name[0]} 给了 {len(args) - 1} 个参数，要 {funcs[name[0]].start}～{funcs[name[0]].stop - 1} 个')
    return n, bad


# Python 拿着 Kotlin 的对象按名字叫：(文件, 在哪个函数 / 类里，空 = 整个文件, 叫它什么, Kotlin 的类, 从哪几个函数交过来的)
CALLBACKS = [
    ('android_bridge', 'init', 'crypto', 'SecureStore', 'init'),
    ('android_bridge', '', '_media_caps', 'MediaCaps', 'set_media_caps'),
    ('android_bridge', '', '_js_engine', 'JsEngine', 'set_js_engine'),
    ('android_bridge', 'set_page_fetcher', 'f', 'PageFetcher', 'set_page_fetcher'),
    ('android_bridge', 'parse', 'note', 'ParseNote', 'parse'),
    ('android_bridge', '_SafeCallback', 'self._cb', 'DownloadCallback', 'download clip_prepare cover danmaku_prepare'),
    ('android_bridge', 'video_resume', 'callback', 'DownloadCallback', 'video_resume'),
    ('android_bridge', 'app_download', 'callback', 'DownloadCallback', 'app_download'),
    ('android_bridge', 'core_update', 'callback', 'ProgressCallback', 'core_update'),
    ('android_bridge', 'comments_fetch', 'callback', 'CommentCallback', 'comments_fetch'),
    ('cloud_bridge', '', '_trash', 'CloudTrash', 'setup'),
    ('cloud_bridge', '', '_network', 'CloudKeepAlive', 'setup'),
    ('cloud_bridge', 'login', 'opener', 'CloudOpener', 'login'),
]


def handed(kotlin):
    """Kotlin 叫 Python 时交过去的自己的对象：{(文件, 函数, Kotlin 的类)}。看参数是不是直接写的类名，或者变量声明的类型"""
    code = {f: Kt(s) for f, s in kotlin.items()}
    classes = {x for kt in code.values() for x in re.findall(r'\b(?:class|object|interface)\s+(\w+)', kt.code)}
    out = set()
    for kt in code.values():
        where = bridge_modules(kt)
        for m, args in kt.calls(CALL):
            for arg in args[1:]:
                name = re.match(r'\w*', arg).group()
                declared = re.findall(rf'\b{name}\s*:\s*(\w+)|\bval {name}\s*=\s*(?:object\s*:\s*)?(\w+)', kt.code[:m.start()]) if arg == name else []
                kind = name if name in classes else next((a or b for a, b in declared[-1:]), '')
                if kind in classes:
                    out.add((where.get(m.group(1)), text_of(args[0])[0], kind))
    return out


def callback_problems(kotlin, bridges):
    """Python 叫的 Kotlin 方法：类里有没有、参数个数对不对。bridges = {文件名: 源码}"""
    given = handed(kotlin)
    known = {(mod, f, cls) for mod, _scope, _who, cls, funcs in CALLBACKS for f in funcs.split()}
    bad = [f'{mod}.{f} 拿到了 Kotlin 的 {cls}，CALLBACKS 这张表里没写，查不到它叫的名字对不对' for mod, f, cls in sorted(given - known)]
    bad += [f'{mod}.{f} 现在拿不到 Kotlin 的 {cls} 了，CALLBACKS 这张表要跟着改' for mod, f, cls in sorted(known - given)]
    code = {f: Kt(s) for f, s in kotlin.items()}
    for mod, scope, who, cls, _funcs in CALLBACKS:
        tree = ast.parse(bridge_api(bridges) if mod == 'android_bridge' else bridges[mod])
        if scope:
            tree = next((x for x in tree.body if getattr(x, 'name', '') == scope), None)
        methods = next((m for m in (kt.methods(cls) for kt in code.values()) if m is not None), None)
        at = f'{mod}.{scope or "…"} 的 {who}'
        if tree is None or methods is None:
            bad.append(f'{at}：没有 {scope if tree is None else cls} 了，CALLBACKS 这张表要跟着改')
            continue
        uses = [x for x in ast.walk(tree) if isinstance(x, ast.Attribute) and ast.unparse(x.value) in (who, 'bridge.' + who)]
        count = {id(x.func): 1000 if any(isinstance(a, ast.Starred) for a in x.args) else len(x.args)
                 for x in ast.walk(tree) if isinstance(x, ast.Call)}
        if not uses:
            bad.append(f'{at}：没有用到了，CALLBACKS 这张表要跟着改')
        for x in uses:
            n = count.get(id(x))
            if x.attr not in methods:
                bad.append(f'{at}.{x.attr}：Kotlin 的 {cls} 里没有')
            elif n is not None and n < 1000 and n not in methods[x.attr]:
                bad.append(f'{at}.{x.attr}：给了 {n} 个参数，Kotlin 那边要 {methods[x.attr].stop - 1} 个')
    return bad


class AndroidLayoutTest(unittest.TestCase):
    def test_screen_files(self):
        for file, name in (('Format', 'fmtSize'), ('EpisodeUi', 'EpisodeDialog'), ('HistoryUi', 'HistoryScreen'),
                           ('TasksUi', 'TasksScreen'), ('VideoCardUi', 'VideoCard'), ('SettingsUi', 'SettingsScreen'),
                           ('HomeUi', 'HomeScreen')):
            with self.subTest(file=file):
                self.assertIn(f'fun {name}(', read(KOTLIN, file + '.kt'))

    def test_models(self):
        self.assertIn('data class QualityOpt', read(KOTLIN, 'Models.kt'))
        for name in ('HistoryModel', 'CommentModel', 'CoreUpdateModel', 'SettingsModel', 'LoginModel'):
            self.assertIn(f'class {name}(', read(KOTLIN, name + '.kt'))
        src = read(KOTLIN, 'ModelJson.kt')
        for func in ('coreInfoOf', 'parseCookies', 'episodesOf', 'parseRecords', 'parseParses', 'qualityOptions'):
            self.assertIn('fun ' + func + '(', src)
        self.assertNotRegex(src, r'\b(?:MainViewModel|PyBridge|viewModelScope|getApplication)\b')

    def test_bridge_exports(self):
        sys.path.insert(0, BRIDGE)
        self.addCleanup(sys.path.pop, 0)
        import android_bridge as b
        for entry in ('download', 'clip_prepare', 'parse', 'history_list', 'cookies_status', 'core_info', 'comments_fetch'):
            self.assertTrue(getattr(b, entry).__module__.startswith('bridge_'), entry)


class BridgeTest(unittest.TestCase):
    """手机版 Kotlin 和 Python 之间互相叫的名字"""

    @classmethod
    def setUpClass(cls):
        cls.kotlin = sources(KOTLIN, '.kt')
        cls.python = {f[:-3]: s for f, s in sources(BRIDGE, '.py').items()}

    def funcs(self, **changed):
        files = self.python | changed
        files['android_bridge'] = bridge_api(files)
        return {f: functions(s) for f, s in files.items()}

    def test_every_call_into_python(self):
        n, bad = bridge_problems(self.kotlin, self.funcs())
        report(self, bad)
        self.assertGreater(n, 60, '只找到这么几处：Kotlin 里叫 Python 的写法变了，上面的查法要跟着改')

    def test_every_call_back_into_kotlin(self):
        report(self, callback_problems(self.kotlin, self.python))

    def test_catches_a_deleted_bridge_function(self):
        """真的查得出来：桥里少一个函数、多一个必填的参数、Kotlin 少给一个参数"""
        src = self.python['android_bridge']
        gone = src.replace('danmaku_prepare = ', 'danmaku_prepare_old = ')
        self.assertIn('没有 danmaku_prepare', ''.join(bridge_problems(self.kotlin, self.funcs(android_bridge=gone))[1]))
        more = self.python['bridge_parse'].replace('def needs_queue(url):', 'def needs_queue(url, why):')
        self.assertIn('needs_queue 给了 1 个参数', ''.join(bridge_problems(self.kotlin, self.funcs(bridge_parse=more))[1]))
        less = dict(self.kotlin, **{'PyBridge.kt': self.kotlin['PyBridge.kt'].replace('"parse_move", id, sectionId', '"parse_move", id')})
        self.assertIn('parse_move 给了 1 个参数', ''.join(bridge_problems(less, self.funcs())[1]))

    def test_catches_other_ways_to_call(self):
        """换一种写法叫 Python，这里认不出来的，要报出来，不能悄悄漏过去"""
        usual = 'module.callAttr("needs_queue", url)'
        self.assertIn(usual, self.kotlin['PyBridge.kt'])
        for other in ('module?.callAttr("needs_queue", url)', 'Python.getInstance().getModule("android_bridge").callAttr("needs_queue", url)',
                      'module.run { callAttr("needs_queue", url) }', 'module\n    .callAttr("needs_queue", url)', 'it.module.callAttr("needs_queue", url)',
                      'module.callAttrThrows("needs_queue", url)'):
            with self.subTest(other):
                changed = dict(self.kotlin, **{'PyBridge.kt': self.kotlin['PyBridge.kt'].replace(usual, other)})
                self.assertIn('认不出来', ''.join(bridge_problems(changed, self.funcs())[1]))
        fine = dict(self.kotlin, **{'PyBridge.kt': self.kotlin['PyBridge.kt'].replace(usual, usual + ' /* callAttr("x") */ // module?.callAttr("y")')})
        self.assertEqual([], bridge_problems(fine, self.funcs())[1])

    def test_catches_a_new_kotlin_object(self):
        """新写的函数也拿着 Kotlin 的对象叫它：表里没写要报出来"""
        usual = 'module.callAttr("needs_queue", url)'
        for declared, given in (('cb: ParseNote', 'cb'), ('x: Int', 'JsEngine'), ('x: Int', 'CloudOpener(app)')):
            with self.subTest(given):
                more = self.kotlin['PyBridge.kt'].replace('fun needsQueue(', f'fun newOne({declared}) = module.callAttr("new_one", {given})\n    fun needsQueue(')
                self.assertIn('android_bridge.new_one 拿到了 Kotlin 的', ''.join(callback_problems(dict(self.kotlin, **{'PyBridge.kt': more}), self.python)))
        gone = self.kotlin['PyBridge.kt'].replace(usual, 'false').replace('module.callAttr("set_js_engine", JsEngine)', 'Unit')
        self.assertNotEqual(gone, self.kotlin['PyBridge.kt'])
        self.assertIn('set_js_engine 现在拿不到 Kotlin 的 JsEngine 了', ''.join(callback_problems(dict(self.kotlin, **{'PyBridge.kt': gone}), self.python)))

    def test_catches_a_renamed_callback(self):
        """真的查得出来：Kotlin 的回调改了名字（Python 那边会悄悄跳过，点取消停不下来）、有默认值但没写 @JvmOverloads"""
        def swap(file, a, b):
            self.assertIn(a, self.kotlin[file])
            return dict(self.kotlin, **{file: self.kotlin[file].replace(a, b)})
        renamed = swap('PyBridge.kt', 'fun is_cancelled()', 'fun isCancelled()')
        self.assertIn('is_cancelled：Kotlin 的 DownloadCallback 里没有', ''.join(callback_problems(renamed, self.python)))
        strict = swap('PageFetcher.kt', '@JvmOverloads', '')
        self.assertIn('fetch：给了 2 个参数，Kotlin 那边要 3 个', ''.join(callback_problems(strict, self.python)))

    def test_kotlin_reader(self):
        """注释、字符串里的括号和逗号不算数"""
        kt = Kt('''val a = f("x, ${if (b) "1, (" else ")"}", ',', g(1, 2), /* 3, */ h { it, 4 }) // )
                   val b = f("""
                     a "b", ( """, Map<String, Int>())''')
        self.assertEqual([4, 2], [len(args) for _m, args in kt.calls(r'\bf')])
        kt = Kt('class A(val x: (Int, Int) -> Unit) { fun a(p: Map<String, Int>, q: Int = 1) {}\n'
                'private fun b() {}\n object In { fun c() {} }\n @JvmOverloads @Synchronized fun d(x: Int, y: Int = 2) = 1 }')
        self.assertEqual({'a': range(2, 3), 'd': range(1, 3)}, kt.methods('A'))


# ---------------------------------------------------------------- 网盘引擎：两端 ↔ main.go

def engine_side(go):
    """main.go 认得的请求（{请求: 它自己用到的参数名}）、发出去的事件"""
    def body(start):
        i = go.index(start)
        return go[i:go.index('\n}', i)]
    key = dict(re.findall(r'^\t(\w+)\s+\S+\s+`json:"(\w+)', body('type params struct'), re.M))
    methods = {'shutdown': set()}
    for name, part in re.findall(r'^\s*"(\w+)":\s*\{inline: (?:true|false), run: func\([^\n]+\n(.*?)^\s*\}\},', body('var methods = '), re.M | re.S):
        methods[name] = {key[p] for p in re.findall(r'\bp\.(\w+)', part)}
    events = re.findall(r'\bevent\{(?:Event: "(\w+)")?', go)
    if '' in events:
        raise AssertionError('main.go 里有一处 event{…} 的名字不是直接写出来的，查不到两端认不认得')
    return methods, set(events)


OPTIONAL = {('refreshAccount', 'force'), ('pauseMany', 'provider'), ('pauseMany', 'loginId'),
            ('resumeMany', 'provider'), ('resumeMany', 'loginId')}


def python_requests(files):
    """电脑版发给引擎的请求：(在哪, 方法名, {参数名})；看不出方法名的，方法名是空的；看不出参数的，参数名里有 '?'。
    浏览器的调试接口（cdp.call('Page.navigate')）长得一样，不算"""
    def names(x):
        if isinstance(x, ast.IfExp):
            return names(x.body) + names(x.orelse)
        return [x.value] if isinstance(x, ast.Constant) and isinstance(x.value, str) else []

    def keys(x, inside=None):
        """inside：在哪个函数里。先存进变量再发的，找这个函数里给那个变量写了什么"""
        if isinstance(x, ast.Dict):
            return {k.value if isinstance(k, ast.Constant) else '?' for k in x.keys}
        if isinstance(x, ast.IfExp):
            return keys(x.body, inside) | keys(x.orelse, inside)
        if isinstance(x, ast.Name) and inside:
            said = [n.value for n in ast.walk(inside) if isinstance(n, ast.Assign) and any(ast.unparse(t) == x.id for t in n.targets)]
            return set().union(*(keys(v) for v in said)) if said else {'?'}
        return set() if x is None or isinstance(x, ast.Constant) and x.value is None else {'?'}
    for file, src in files.items():
        tree, inside = ast.parse(src), {}
        for f in ast.walk(tree):                    # 从外往里走，所以里面的函数会盖掉外面的
            if isinstance(f, (ast.FunctionDef, ast.Lambda)):
                inside.update(dict.fromkeys(map(id, ast.walk(f)), f if isinstance(f, ast.FunctionDef) else inside.get(id(f))))
        for x in ast.walk(tree):
            if isinstance(x, ast.Call) and isinstance(x.func, ast.Attribute) and x.func.attr in ('call', 'call_sync') and x.args:
                got = names(x.args[0])
                if ast.unparse(x.func.value).endswith('cdp') or any('.' in g for g in got):
                    continue
                args = x.args[1:2] + [k.value for k in x.keywords if k.arg == 'params']
                for name in got or ['']:
                    yield f'{file}:{x.lineno}', name, keys(args[0] if args else None, inside.get(id(x)))
            elif isinstance(x, ast.Dict) and 'method' in keys(x):       # 自己拼的整条请求（取消）
                part = {k.value: v for k, v in zip(x.keys, x.values) if isinstance(k, ast.Constant)}
                for name in names(part['method']):
                    yield f'{file}:{x.lineno}', name, keys(part.get('params'), inside.get(id(x)))


def kotlin_requests(files):
    """手机版发给引擎的请求，格式和上面一样"""
    for file, src in files.items():
        kt = Kt(src)
        who = r'(?<![\w.])(?:PanEngine\.)?' if file == 'PanEngine.kt' else r'\bPanEngine\.'
        for m, args in kt.calls(who + r'(?:call|callBlocking)'):
            at = f'{file}:{kt.line(m)}'
            if kt.code[:m.start()].endswith('fun ') or file == 'PanEngine.kt' and args[0] == 'method':
                continue                                                # 它们自己的定义
            said = args[1] if len(args) > 1 else ''
            if re.fullmatch(r'\w+', said) and said != 'null':            # 先存进变量再发的：从写那个变量的地方看起
                said = kt.text[(list(re.finditer(rf'\bva[lr] {said}\b', kt.code[:m.start()])) or [m])[-1].start():m.start()] or '?'
            keys = set(re.findall(r'\.put\("(\w+)"', said)) or {'?'} - {'?' if 'JSONObject()' in said or said in ('', 'null') else ''}
            for name in text_of(args[0]) or ['']:
                yield at, name, keys
        for m in re.finditer(r'\.put\("method", "(\w+)"\)\.put\("params", JSONObject\(\)\.put\("(\w+)"', kt.text):
            yield f'{file}:{kt.line(m)}', m.group(1), {m.group(2)}


class EngineTest(unittest.TestCase):
    """两端发给网盘引擎的请求、收的事件"""

    @classmethod
    def setUpClass(cls):
        cls.methods, cls.events = engine_side(read(ENGINE))

    def check(self, requests, least):
        requests, bad = list(requests), []
        for at, name, keys in requests:
            if name not in self.methods:
                bad.append(f'{at} 引擎没有 {name}' if name else f'{at} 看不出发的是什么请求')
                continue
            want = self.methods[name]
            if '?' in keys:
                bad.append(f'{at} {name} 给了什么参数看不出来，直接写在请求里')
            elif keys - want:
                bad.append(f'{at} {name} 的参数 {"、".join(sorted(keys - want))} 引擎不认')
            elif less := {k for k in want - keys if (name, k) not in OPTIONAL}:
                bad.append(f'{at} {name} 少给了 {"、".join(sorted(less))}（真的可以不给的话，写进 OPTIONAL）')
        report(self, bad)
        self.assertGreater(len(requests), least, '只找到这么几处：发请求的写法变了，上面的查法要跟着改')

    def test_kotlin_status_and_error_codes(self):
        files = sources(KOTLIN, '.kt')
        for path, src in files.items():
            if path != 'TaskStatus.kt':
                self.assertNotRegex(src, r'\bstatus\s*(?:[!=]=|=)\s*"[a-z]+"', path)
            if path in ('TgModel.kt', 'PanModel.kt'):
                self.assertNotRegex(src, r'"(?:请先登录|登录已|API ID|过期)" in e|e != "已取消"', path)
        values = re.findall(r'const val (\w+) = "(\w+)"', files['TaskStatus.kt'])
        self.assertEqual({k: k.lower() for k in 'QUEUED RUNNING PAUSED FAILED COMPLETED DONE CANCELLED MERGING CONVERTING BURNING SAVING FINISHING'.split()},
                         dict(values))

    def test_protocol(self):
        spec = json.loads(read(ROOT, 'pan', 'protocol.json'))
        self.assertNotIn('switch method', read(ENGINE))
        self.assertCountEqual([item['request']['method'] for item in spec['methods']], list(self.methods))
        self.assertCountEqual([item['event'] for item in spec['events']], list(self.events))
        for item in spec['methods']:
            req, reply = item['request'], item['reply']
            self.assertEqual(set(req['params']), self.methods[req['method']], req['method'])
            self.assertEqual(req['id'], reply['id'])
            self.assertIn('result', reply)
        self.assertEqual('session_expired', spec['failure']['code'])

    def test_engine_side(self):
        want = {'openShare': {'link', 'pwd'}, 'tgOpen': {'url'}, 'shutdown': set(), 'cancel': {'request'}, 'removeMany': {'ids', 'deleteFile'}}
        self.assertEqual(want, {k: self.methods.get(k) for k in want})
        inline = set(re.findall(r'"(\w+)":\s*\{inline: true,', read(ENGINE)))
        self.assertTrue({'cancel', 'pause', 'resume', 'listTasks'} <= inline <= set(self.methods))
        self.assertFalse({'tgScan', 'openShare', 'saveSettings'} & inline)
        with self.assertRaisesRegex(AssertionError, '不是直接写出来的'):
            engine_side(read(ENGINE).replace('event{Event: "captcha"}', 'event{Event: name}'))

    def test_catches_wrong_params(self):
        """真的查得出来：别的请求有、这个请求没有的参数，少给的，先存进变量再发的写错了字"""
        app, phone = sources(APP, '.py'), sources(KOTLIN, '.kt')
        for find, files, name, a, b, say in (
                (python_requests, app, 'pan_ui.py', "win.pan.call('resume', {'id': t['id']})", "win.pan.call('resume', {'ids': t['id']})", 'resume 的参数 ids 引擎不认'),
                (python_requests, app, 'pan_ui.py', "win.pan.call('resume', {'id': t['id']})", "win.pan.call('resume')", 'resume 少给了 id'),
                (python_requests, app, 'tg_ui.py', "'apiHash'", "'apiHashh'", 'tgSetApi 的参数 apiHashh 引擎不认'),
                (kotlin_requests, phone, 'PanModel.kt', '"pauseMany", JSONObject().put("ids"', '"pauseMany", JSONObject().put("id"', 'pauseMany 的参数 id 引擎不认'),
                (kotlin_requests, phone, 'TgModel.kt', '.put("apiHash"', '.put("hash"', 'tgSetApi 的参数 hash 引擎不认')):
            with self.subTest(say):
                self.assertIn(a, files[name])
                with self.assertRaisesRegex(AssertionError, say):
                    self.check(find(dict(files, **{name: files[name].replace(a, b)})), 0)

    def test_desktop_requests(self):
        self.check(python_requests(sources(APP, '.py')), 50)

    def test_desktop_net_methods(self):
        """pan._NET_METHODS：要连网的请求，发之前先告诉引擎代理"""
        names = ast.literal_eval(one(r'^_NET_METHODS = (\{.+\})', read(APP, 'pan.py'), '_NET_METHODS'))
        self.assertEqual(set(), names - set(self.methods))

    def test_phone_requests(self):
        self.check(kotlin_requests(sources(KOTLIN, '.kt')), 45)

    def test_both_sides_know_every_event(self):
        self.assertIn('tasks', self.events)
        pan = read(APP, 'pan.py')
        self.assertEqual(self.events, {x for x in re.findall(r"if ev == '(\w+)'", pan) if x[0] != '_'}, 'app/pan.py 的 _dispatch')
        kt = Kt(read(KOTLIN, 'PanEngine.kt'))
        i = kt.code.index('{', kt.text.index('when (msg.optString("event"))'))
        self.assertEqual(self.events, set(re.findall(r'^\s*"(\w+)" ->', kt.text[i:kt.close(i)], re.M)), 'PanEngine.kt 的 dispatch')


# ---------------------------------------------------------------- 手机版带上了哪些 app/*.py

# 没带上，但只在电脑上走得到的：哪个函数里 → 用到谁
PC_ONLY = {
    ('danmaku._work_dir', 'render_files'),   # 手机自己烧录弹幕
    ('danmaku.burn', 'render_files'),
    ('danmaku.burn', 'ffmpeg_runner'),
    ('core/errors.site_cookies_fresh', 'site_login'),                    # 前面先判断了是不是 Windows
    ('core/errors.site_logged_in', 'site_login'),
    ('core/manager.DownloadManager._build_opts', 'ffdl'),                 # DownloadManager 是电脑版的下载队列，手机用 android_bridge.download
    ('core/manager.DownloadManager._embed_subs', 'proc_job'),
    ('core/manager.DownloadManager._make_gif', 'gif'),
    ('core/manager.DownloadManager._extract_audio', 'ffmpeg_runner'),  # 手机由 Muxer 取音轨
    ('sniffer._browser_for', 'site_login'),                       # 手机用系统的网页组件，不开浏览器
}


def app_imports(src, depth=1):
    """这份 Python 用到的同目录模块（app/ 里的）：(模块, 在哪个函数里，最外层是空的)"""
    def walk(node, inside):
        for x in ast.iter_child_nodes(node):
            names = []
            if isinstance(x, ast.ImportFrom) and (x.level == depth or (x.module or '').split('.')[0] == 'app'):
                mod = x.module if x.level else (x.module + '.').split('.', 1)[1].strip('.')
                names = [mod.split('.')[0]] if mod else [a.name for a in x.names]
            elif isinstance(x, ast.Import):
                names = [a.name.split('.')[1] for a in x.names if a.name.startswith('app.')]
            yield from ((n, inside) for n in names)
            named = isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            yield from walk(x, f'{inside}.{x.name}'.strip('.') if named else inside)
    return list(walk(ast.parse(src), ''))


class OfflineLayoutTest(unittest.TestCase):
    def test_offline_entry_and_slow_suites(self):
        import test_core_offline as entry
        self.assertEqual({c.__name__ for c in vars(entry).values() if isinstance(c, type) and getattr(c, 'slow', False)},
                         {'FastDownloadTest', 'PhoneOfflineTest', 'FragFixTest'})
        for cls in (entry.FastDownloadTest, entry.PhoneOfflineTest, entry.FragFixTest, entry.CommentFetchTest):
            self.assertTrue(cls.__module__.startswith('offline.'), cls.__name__)
            self.assertTrue(unittest.defaultTestLoader.getTestCaseNames(cls))


class SharedHelpersTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sandbox()

    def test_shared_file_operations(self):
        for module in ('comments', 'gdrive', 'runtime_update', 'site_login', 'fastdl', 'app_update', 'core_update'):
            with self.subTest(module=module):
                self.assertIn('fsutil', {m for m, _ in app_imports(read(APP, module + '.py'))})

    def test_write_failure_and_other_files(self):
        import hashlib
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from app import config, fsutil
        with tempfile.TemporaryDirectory() as folder:
            path, other, user = (Path(folder, n) for n in ('a.json', 'b.json.tmp', '手写.txt'))
            for p in (path, other, user):
                p.write_bytes(p.name.encode())
            with patch('os.replace', side_effect=PermissionError):
                for write in (fsutil.write_json, config.write_json):
                    with self.assertRaises(PermissionError):
                        write(str(path), {'名': 1})
                    self.assertEqual(path.read_bytes(), b'a.json')
            fsutil.write_json(str(path), {'名': 1}, ensure_ascii=False)
            self.assertEqual(path.read_bytes(), '{"名": 1}'.encode())
            self.assertEqual(fsutil.sha256(path, 2), hashlib.sha256(path.read_bytes()).hexdigest())
            self.assertEqual(set(Path(folder).iterdir()), {path, other, user})
            for p in (other, user):
                self.assertEqual(p.read_bytes(), p.name.encode())

    def test_ffmpeg_runner(self):
        for module in ('ffdl', 'danmaku', 'proc_job'):
            with self.subTest(module=module):
                self.assertIn('ffmpeg_runner', {m for m, _ in app_imports(read(APP, module + '.py'))})
        from app import ffmpeg_runner as runner
        from unittest.mock import Mock
        proc = Mock(returncode=0, stdout=['out_time_us=N/A\n', 'out_time_us=1500000\n', 'out_time_us=9000000\n'],
                    stderr=[])
        seen = []
        runner.read_render(proc, 3, seen.append, None)
        self.assertEqual(seen, [0.5, 1.0])
        with self.assertRaises(InterruptedError):
            runner.read_render(proc, 3, seen.append, lambda: True)
        proc.kill.assert_called_once()


class CoreLayoutTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sandbox()

    def test_core_package(self):
        from app import core
        self.assertTrue(hasattr(core, '__path__'))
        for name in ('Parser', 'DownloadManager', 'DownloadTask', 'QualityOption', 'ParsedVideo', 'yt', 'fetch_file'):
            self.assertTrue(callable(getattr(core, name)), name)

    def test_task_fields(self):
        import dataclasses
        from app import core, task_store
        task = core.DownloadTask
        self.assertTrue(dataclasses.is_dataclass(task))
        fields = {f.name for f in dataclasses.fields(task)}
        video = core.ParsedVideo('url', {}, '', '', 0, '', [])
        opt = core.QualityOption('label', 'tag', 'id', 'video', size=7)
        a, b = (task(video, opt, '.', save_cover=True) for _ in range(2))
        self.assertFalse(hasattr(a, '_slim_info'))
        task_store._snapshot([a])
        self.assertIs(a._slim_info[0], video.info)
        self.assertFalse(hasattr(b, '_slim_info'))
        self.assertEqual(set(vars(a)) | {'_slot', '_last_emit', '_new_gallery_dir'}, fields)
        self.assertIs(task.__eq__, object.__eq__)
        self.assertIs(task.__repr__, object.__repr__)
        self.assertEqual((a.id + 1, 7, False, True), (b.id, b.total, b.save_cover, b._settled.is_set()))
        for name in ('extras', '_stream_progress', '_frag', 'files', '_settled', 'attachments'):
            self.assertIsNot(getattr(a, name), getattr(b, name), name)


class AndroidSyncListTest(unittest.TestCase):
    """手机版只带上 build.gradle.kts 的 syncPythonCore 里列出的 app/*.py：用到的同目录模块都要在里面。
    开头的 import 漏了，手机版一启动就 ImportError；函数里的漏了，用到那个功能才出错"""

    @classmethod
    def setUpClass(cls):
        gradle = Kt(read(GRADLE)).text          # 去掉注释：注释掉的文件没有带上
        block = gradle[gradle.index('register<Sync>("syncPythonCore")'):]
        patterns = re.findall(r'"([\w/*]+\.py)"', block[:block.index('into(layout')])
        cls.listed = {os.path.relpath(f, APP).replace('\\', '/')[:-3] for p in patterns
                      for f in (glob.glob(os.path.join(APP, p)) if '*' in p else [os.path.join(APP, p)])}
        cls.modules = {f[:-3] for f in sources(APP, '.py')}
        cls.packages = {f.split('/')[0] for f in cls.modules if f.endswith('/__init__')}
        cls.bundled = cls.listed | {p for p in cls.packages if p + '/__init__' in cls.listed}

    def test_listed_files_exist(self):
        self.assertIn('core/__init__', self.listed)
        self.assertEqual(set(), {m for m in self.modules - self.listed if m.startswith('core/')})
        self.assertEqual(set(), self.listed - self.modules, '名单里有，app/ 里没有')

    def test_every_import_is_listed(self):
        used = set()
        for name in sorted(self.listed):
            for mod, inside in app_imports(read(APP, name + '.py'), name.count('/') + 1):
                if mod not in self.modules | self.packages or mod in self.bundled:
                    continue
                at = f'{name}.{inside}'.strip('.')
                used.add((at, mod))
                self.assertIn((at, mod), PC_ONLY, f'app/{name}.py 的 {inside or "开头"} 用到 app/{mod}.py，但 build.gradle.kts 的同步名单里没有。'
                                                       '手机走得到就加进名单，走不到就写进 PC_ONLY')
        self.assertEqual(set(), PC_ONLY - used, '这几个不用再写在 PC_ONLY 里了')

    def test_bridges_use_listed_modules(self):
        for file, src in sources(BRIDGE, '.py').items():
            for mod, inside in app_imports(src):
                if mod in self.modules | self.packages:
                    self.assertIn(mod, self.bundled, f'{file} 的 {inside} 用到 app/{mod}.py，但同步名单里没有')


# ---------------------------------------------------------------- 两端各写了一份的规则

def python_rule(src, name):
    """name = re.compile(…) 里的正则：用到的别的常量（f'…{_HOST}…'）也代进去"""
    values = {x.targets[0].id: x.value for x in ast.parse(src).body if isinstance(x, ast.Assign) and isinstance(x.targets[0], ast.Name)}

    def text(x):
        if isinstance(x, ast.JoinedStr):
            return ''.join(text(values[v.value.id]) if isinstance(v, ast.FormattedValue) else v.value for v in x.values)
        return ast.literal_eval(x)
    return text(values[name].args[0])


def kotlin_rule(src, name):
    """val name = Regex("…" + "…", …) 里的正则：用到的别的常量（"…$HOST…"）也代进去"""
    code = Kt(src).text
    part = r'"(?:[^"\\]|\\.)*"'

    def text(what):
        m = re.search(rf'\bval {what} = (?:Regex\()?((?:{part}[\s+]*)+)', code)
        if not m:
            raise AssertionError(f'Kotlin 里没有找到 {what}：写法变了，这里要跟着改')
        raw = ''.join(x[1:-1] for x in re.findall(part, m[1]))
        raw = re.sub(r'\$([A-Za-z_]\w*)', lambda m: text(m[1]).replace('\\', '\\\\'), raw)
        return re.sub(r'\\(.)', r'\1', raw)
    return text(name)


class PrivateLinkTest(unittest.TestCase):
    def test_public_repo_is_not_a_share_id(self):
        from no_leak import link_ids
        repo = 'https://github.com/OpenListTeam/OpenList'
        self.assertFalse(link_ids(repo))
        self.assertFalse(link_ids(repo + '/'))
        # 仓库名碰巧也是别的链接的编号时，仍要拦住，不能把这个词整体放行。
        self.assertIn('OpenList', link_ids(repo + '\nhttps://example.org/s/OpenList'))
        self.assertIn('TestId123', link_ids(repo + '?id=TestId123'))
        self.assertIn('OpenListTeam', link_ids('https://example.org/OpenListTeam/OpenList'))


class LinkRuleTest(unittest.TestCase):
    """哪些链接交给网盘引擎、交给 Telegram，两端各有一份正则，要一字不差。只改了一边，同一条链接在另一边会被当成网页去解析"""
    RULES = [('pan.py', '_PAN_URL_RE', 'PanModel.kt', 'PAN_URL'), ('pan.py', '_PAN_TEXT_RE', 'PanModel.kt', 'PAN_TEXT'),
             ('tg.py', '_TG_URL_RE', 'TgModel.kt', 'TG_URL'), ('tg.py', '_TG_TEXT_RE', 'TgModel.kt', 'TG_TEXT')]

    def test_same_on_both_sides(self):
        for py, a, kt, b in self.RULES:
            with self.subTest(a):
                self.assertEqual(python_rule(read(APP, py), a), kotlin_rule(read(KOTLIN, kt), b), f'app/{py} 的 {a} 和 {kt} 的 {b} 不一样')

    def test_reads_the_real_rules(self):
        """读出来的真的是那条规则（不是空的、常量代进去了），少一个域名看得出来"""
        rule = python_rule(read(APP, 'tg.py'), '_TG_URL_RE')
        self.assertTrue(re.match(rule, 'https://t.me/durov') and not re.match(rule, 'https://t.me/share/url?url=x'), rule)
        src = read(KOTLIN, 'PanModel.kt')
        self.assertTrue(re.match(kotlin_rule(src, 'PAN_URL'), 'https://www.123865.com/s/a'))
        self.assertNotEqual(kotlin_rule(src, 'PAN_URL'), kotlin_rule(src.replace('|123865\\\\.com', '', 1), 'PAN_URL'))


# ---------------------------------------------------------------- 读写文字都要写编码

def no_encoding(src):
    """用文字方式读写文件、没写 encoding 的：[(行号, 那一句)]"""
    def modes(x):               # 'ab' if 接着下 else 'wb'：两个都看
        return modes(x.body) | modes(x.orelse) if isinstance(x, ast.IfExp) else {x.value if isinstance(x, ast.Constant) else '看不出来'}
    bad = []
    for x in ast.walk(ast.parse(src)):
        if not isinstance(x, ast.Call) or any(k.arg == 'encoding' for k in x.keywords):
            continue
        name = x.func.id if isinstance(x.func, ast.Name) else x.func.attr if isinstance(x.func, ast.Attribute) else ''
        if name == 'fdopen' or name == 'open' and isinstance(x.func, ast.Name):
            mode = next((k.value for k in x.keywords if k.arg == 'mode'), x.args[1] if len(x.args) > 1 else ast.Constant('r'))
            if all('b' in m for m in modes(mode)):
                continue
        elif name not in ('read_text', 'write_text') and not name.endswith('FileHandler'):
            continue
        bad.append((x.lineno, ast.unparse(x)))
    return bad


class EncodingTest(unittest.TestCase):
    """不写编码就用系统的，中文 Windows 是 GBK：用户原来的设置、历史是 UTF-8 的，读出来不对，有的还会被当成坏文件、全部变回默认"""

    def test_every_text_file(self):
        files = {f'app/{f}': s for f, s in sources(APP, '.py').items()} | sources(BRIDGE, '.py') | {'main.py': read(ROOT, 'main.py')}
        report(self, [f'{f}:{n} 没写 encoding：{what}' for f, s in files.items() for n, what in no_encoding(s)])

    def test_catches(self):
        for line in ('open(p)', "open(p, 'w')", "open(p, mode='a')", "open(p, 'r' if x else 'rb')", 'open(p, m)', "os.fdopen(n, 'w')",
                     'Path(p).read_text()', 'p.write_text(s)', "logging.FileHandler('a.log')"):
            self.assertEqual([1], [n for n, _what in no_encoding(line)], line)
        for line in ("open(p, 'rb')", "open(p, encoding='utf-8')", "open(p, 'ab' if x else 'wb')", "p.write_text(s, encoding='utf-8')",
                     'webbrowser.open(url)', 'card.open()', 'opener.open(req, timeout=3)'):
            self.assertEqual([], no_encoding(line), line)


class SharedRulesTest(unittest.TestCase):
    """代码地图第六节，保留两端原来的页面、用语和配色差异。"""

    def test_site_keys(self):
        from app import login_check as lc
        src = read(KOTLIN, 'SiteLoginActivity.kt')
        def block(name):
            return src.split('val ' + name + ' = ', 1)[1].split('\n)', 1)[0]
        self.assertEqual(set(re.findall(r'"([\w.]+)"', block('SUFFIX_TWO'))), lc._SUFFIX2)
        self.assertEqual(dict(re.findall(r'"([\w.]+)" to "([\w.]+)"', block('SITE_ALIASES'))), lc.ALIASES)
        self.assertIn('val key = siteKey(host)', src)
        self.assertIn('return _sites.host_key(domain)', read(BRIDGE, 'bridge_login.py'))

    def test_gif(self):
        from app import gif
        src = read(KOTLIN, 'GifMaker.kt')
        for name in ('MAX_FPS', 'MIN_FPS', 'MIN_SIDE', 'TRIES'):
            self.assertEqual(getattr(gif, name), float(one(r'^\s*private const val ' + name + r' = ([\d.]+)', src, name)))
        # 调色板、降帧与缩图的系数，以及何时提示压缩。
        py = read(APP, 'gif.py').split('def shrink(', 1)[1].split('def _probe', 1)[0]
        for val in ('128', '0.78', '0.8', '0.96', '0.85', '0.7'):
            for code in (src, py):
                self.assertRegex(code, r'(?<![\d.])' + re.escape(val) + r'(?![\d.])')

    def test_greetings(self):
        from app import greetings as g
        src = read(KOTLIN, 'Greetings.kt')
        def strings(body):
            return re.findall(r'"([^"]*)"', body)
        periods = re.findall(r'Period\((\d+), (\d+), "(\w+)", listOf\((.*?)\)\)', src)
        self.assertEqual([(int(a), int(b), k, strings(words)) for a, b, k, words in periods], g.PERIODS)
        fixed = re.findall(r'Triple\((\d+) to (\d+), (\d+), listOf\((.*?)\)\)', src)
        self.assertEqual([(int(a), int(b), int(n), strings(words)) for a, b, n, words in fixed], g.FIXED_HOLIDAYS)
        for field, want in [('lunar', g.LUNAR_HOLIDAYS), ('lunarText', g.LUNAR_TEXT)]:
            part = src.split('val ' + field + ' = mapOf(', 1)[1].split('\n    )')[0]
            self.assertEqual({key: strings(words) for key, words in re.findall(r'"([^"]+)" to listOf\((.*?)\)', part)}, want)
        general = strings(src.split('val general = listOf(', 1)[1].split(')')[0])
        self.assertEqual(general + ['网盘里有什么要搬下来的？'], g.GENERAL)

    def test_colors(self):
        # 不导入 Qt，少装依赖的 Linux 检查也能跑。
        desktop = {n.targets[0].id: n.value for n in ast.parse(read(APP, 'theme.py')).body
                   if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name)}
        src = read(KOTLIN, 'Theme.kt')
        platforms = dict(re.findall(r'"([^"]+)" to Color\(0xFF(\w{6})\)', src))
        pc = ast.literal_eval(desktop['PLATFORM_COLORS'])
        self.assertEqual({k: '#' + v.lower() for k, v in platforms.items()},
                         {k: v for k, v in pc.items() if k not in ('Facebook', 'Twitch', '西瓜视频')})
        for name in ('Light', 'Dark', 'Oled'):
            block = src.split('val ' + name + 'Palette = Palette(', 1)[1].split('\n)')[0]
            colors = dict(re.findall(r'(\w+) = Color(?:\(0x(\w{8})\)|\.White)', block))
            self.assertEqual(len(colors), 32)
            d = desktop[name.upper()]
            table = {k.value.replace('_', ''): v for k, v in zip(d.keys, d.values)}
            for key, value in colors.items():
                n = table[key.lower()]
                if isinstance(n, ast.Call):
                    rgb, alpha = (a.value for a in n.args)
                    expected = f'{round(alpha * 255):02x}' + rgb[1:]
                else:
                    expected = 'ff' + n.value[1:]
                # 既有的桌面与手机配色差异也各自固定，不能一边随便改。
                differences = {('Light', 'bg'): ('fcfcfb', 'f9f9f7'), ('Light', 'sidebar'): ('fafaf9', 'f3f3f0'),
                               ('Light', 'subtle'): ('f3f3f0', 'f0efec'), ('Light', 'selected'): ('efeeea', 'e7e6e1'),
                               ('Oled', 'subtle'): ('141414', '161616')}
                if (name, key) in differences:
                    pc, phone = differences[name, key]
                    self.assertEqual((expected.lower(), value.lower()), ('ff' + pc, 'ff' + phone))
                else:
                    self.assertEqual((value or 'ffffffff').lower(), expected.lower(), (name, key))

    def test_danmaku_areas(self):
        from app.config import DANMAKU_AREAS, Settings
        src = read(KOTLIN, 'MainViewModel.kt')
        rows = re.findall(r'(\d+) to "([^"]+)"', src.split('val DANMAKU_AREAS = linkedMapOf(', 1)[1].split(')')[0])
        self.assertEqual([int(k) for k, v in rows], list(DANMAKU_AREAS))
        for k, v in rows:
            self.assertIn(v, DANMAKU_AREAS[int(k)])
        self.assertIn(f'getInt("danmaku_area", {Settings().danmaku_area})', src)


# ---------------------------------------------------------------- 版本号

def numbers(v):
    return tuple(int(x) for x in v.split('.'))


def check_growth(version, current, base, versions):
    previous = base.get('version') if isinstance(base, dict) else None
    if not isinstance(previous, str) or not re.fullmatch(r'\d+(\.\d+)+', previous) or numbers(previous) >= numbers(version):
        raise AssertionError('上一正式版基线缺失或版本不正确')
    before = base.get('versionCode')
    if type(before) is not int or before < 1:
        raise AssertionError('上一正式版基线缺少有效的 versionCode')
    if any(numbers(previous) < numbers(v) < numbers(version) for v in versions):
        raise AssertionError('存在更新的正式版，请复核 tools/android_baseline.json')
    if current <= before:
        raise AssertionError(f'versionCode {current} 必须大于 v{previous} 的 {before}')


class VersionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.version = one(r"^APP_VERSION = '([\d.]+)'", read(APP, '__init__.py'), 'APP_VERSION')
        cls.gradle, cls.needs = read(GRADLE), read(ROOT, 'requirements.txt')

    def test_both_apps(self):
        self.assertEqual(self.version, one(r'^\s*versionName = "([\d.]+)"', self.gradle, 'versionName'), '电脑版和手机版的版本号不一样')

    def test_version_code_grows(self):
        """上一正式版来自已核对的记录。即使只有当前提交，也必须比较。"""
        base = json.loads(read(ROOT, 'tools', 'android_baseline.json'))
        code = r'^\s*versionCode = (\d+)\s*$'
        current = int(one(code, self.gradle, 'versionCode'))
        tags = subprocess.check_output(['git', '-C', ROOT, 'tag', '--list', 'v*']).decode('utf-8')
        versions = [t[1:] for t in tags.split() if re.fullmatch(r'v\d+(\.\d+)+', t)]
        check_growth(self.version, current, base, versions)
        previous = base['version']
        notes = [n[:-3] for n in os.listdir(os.path.join(ROOT, '发布说明')) if re.fullmatch(r'\d+(\.\d+)+\.md', n)]
        self.assertEqual(previous, max((v for v in notes if numbers(v) < numbers(self.version)), key=numbers),
                         '请按上一正式版复核基线')
        if previous in versions:
            tagged = subprocess.check_output(['git', '-C', ROOT, 'show', f'v{previous}:android/app/build.gradle.kts'])
            self.assertEqual(base['versionCode'], int(one(code, tagged.decode('utf-8'), '标签的 versionCode')))
        print(f"versionCode v{previous} = {base['versionCode']} -> {self.version} = {current}，已核对增长", flush=True)

    def test_growth_baseline(self):
        base = {'version': '2.8.1', 'versionCode': 21}
        for versions in ([], ['2.7.1'], ['2.7.1', '2.8.1']):
            with self.subTest(versions=versions):
                check_growth('2.9.0', 22, base, versions)
                for bad in (21, 20):
                    with self.assertRaisesRegex(AssertionError, 'versionCode'):
                        check_growth('2.9.0', bad, base, versions)
        for bad in ({}, {'versionCode': 21}, {'version': '2.8.1'}, dict(base, versionCode=0),
                    dict(base, versionCode=True), dict(base, version='2.9.0')):
            with self.assertRaises(AssertionError):
                check_growth('2.9.0', 22, bad, [])
        with self.assertRaises(AssertionError):
            check_growth('2.9.0', 22, base, ['2.8.2'])

    def test_required_cases(self):
        import release_check as checks
        for group, case in [('core_offline', 'SameNameTest.test_sequential'),
                            ('core_offline', 'OriginalAudioTest.test_save'),
                            ('consistency', 'VersionTest.test_version_code_grows')]:
            required = checks.REQUIRED[group]
            self.assertIn(case, required)
            records = ''.join(f'VD-OK {item}\n' for item in required)
            self.assertFalse(checks.missing_tests(group, records))
            for reason in ('', f"{case} ... skipped '没有工具'\n", f'{case} ... ok\n'):
                self.assertEqual(checks.missing_tests(group, records.replace(f'VD-OK {case}\n', reason)), [case])
        windows = read(ROOT, '.github', 'workflows', 'ci.yml').split('  windows:', 1)[1].split('  linux:', 1)[0]
        self.assertIn('ci_ffmpeg.py', windows)
        self.assertNotIn('--no-ffmpeg', windows)
        self.assertNotIn('--bare', windows)
        for group in ('两端一致性', '核心离线测试'):
            self.assertIn(group, windows)

    def test_parser_core(self):
        """解析内核（yt-dlp 和配套的 yt-dlp-ejs）：两端锁的是同一个版本，装着的也是它"""
        for pip, kotlin in (('yt-dlp', 'ytDlpVersion'), ('yt-dlp-ejs', 'ytDlpEjsVersion')):
            want = one(rf'^{pip}(?:\[[^\]]*\])?==([\d.]+)', self.needs, f'requirements.txt 的 {pip}')
            self.assertEqual(want, one(rf'^val {kotlin} = "([\d.]+)"', self.gradle, kotlin), f'{pip}：requirements.txt 和 build.gradle.kts 不一样')
            self.assertEqual(numbers(want), numbers(importlib.metadata.version(pip)), f'{pip}：装着的不是 requirements.txt 里锁的版本')

    def test_locked_packages(self):
        for package in ('requests', 'segno'):
            with self.subTest(package=package):
                expected = one(rf'^{package}==([\d.]+)', self.needs, package)
                self.assertIn(f'install("{package}=={expected}")', self.gradle)
        self.assertIn('ndkVersion = ', self.gradle)
        self.assertIn('ndk/$ndkVersion', self.gradle)

    def test_android_engine_storage(self):
        """保留安卓 DNS 所需的 cgo，同时排除未确认许可的旧 SQLite 适配层。"""
        import release_check
        tags = one(r'val goTags = "([^"]+)"', self.gradle, '安卓引擎构建标签')
        self.assertIn('commandLine("go", "build", "-tags", goTags,', self.gradle)
        self.assertIn('inputs.property("goTags", goTags)', self.gradle)
        self.assertIn('environment("CGO_ENABLED", "1")', self.gradle)
        self.assertIn('nosqlite', tags.split(','))
        checks = release_check.checks()
        for label in ('Go vet', 'Go vet（安卓）', 'Go 测试'):
            cmd, _, _ = checks[label]
            self.assertEqual(cmd[cmd.index('-tags') + 1], tags, label)
        self.assertIn(f"'-tags', '{tags}'", read(ROOT, 'tools', 'build_release.py'))
        for script in ('启动.bat', '编译网盘引擎.bat'):
            self.assertIn(f'go build -tags {tags} ', read(ROOT, script), script)
        manifest = json.loads(read(ROOT, 'notices', 'manifest.json'))
        for platform in ('android', 'windows'):
            modules = manifest[platform]['go']
            self.assertFalse(any(name.startswith('github.com/go-llsqlite/') for name in modules), platform)
            self.assertTrue(any(name.startswith('go.etcd.io/bbolt@') for name in modules), platform)

    def test_constraints(self):
        def pins(lines):
            data = {}
            for line in lines.splitlines():
                if not line or line.startswith('#'):
                    continue
                name, version = re.fullmatch(r'([\w.-]+)(?:\[[^]]+\])?==(\S+)\s*(?:#.*)?', line).groups()
                data[re.sub('[-_.]+', '-', name.lower())] = version
            return data
        locked = pins(read(ROOT, 'constraints.txt'))
        for name, version in pins(self.needs).items():
            self.assertEqual(locked.get(name), version, name)

    def test_notice_texts_and_inventory(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        import shutil
        root = Path(ROOT)
        for name in ('common', 'windows', 'android'):
            self.assertTrue((root / 'notices' / (name + '.txt')).is_file(), f'缺随包文本 {name}')
        import notices
        notices.check_sources(root)
        with TemporaryDirectory() as temp:
            d = Path(temp) / 'notices'
            shutil.copytree(root / 'notices', d)
            for name in ('common', 'windows', 'android'):
                text = d / (name + '.txt')
                backup = text.read_bytes()
                text.unlink()
                with self.assertRaises(ValueError):
                    notices.check_texts(d)
                text.write_bytes(backup[:-1])
                with self.assertRaises(ValueError):
                    notices.check_texts(d)
                text.write_bytes(backup)
            notices.check_texts(d)
            for changed in (['a'], ['a', 'b', 'extra'], ['a', 'wrong']):
                with self.assertRaises(ValueError):
                    notices.compare('test', ['a', 'b'], changed)

    def test_windows_native_inventory(self):
        import hashlib
        import io
        import notices
        from zipfile import ZipFile
        lock = {'_internal/x.dll': hashlib.sha256(b'v1').hexdigest()}
        for name, data in (('链接解析下载器/_internal/x.dll', b'v1'),
                           ('链接解析下载器/_internal/x.dll', b'v2'),
                           ('_internal/x.dll', b'v1')):
            with self.subTest(name=name, data=data), ZipFile(io.BytesIO(), 'w') as archive:
                archive.writestr(name, data)
                archive.writestr('链接解析下载器/LinkDownloader.exe', b'new')
                if name.startswith('链接') and data == b'v1':
                    notices.check_native(archive, 'windows', lock)
                else:
                    with self.assertRaises(ValueError):
                        notices.check_native(archive, 'windows', lock)

    def test_android_runtime_contents(self):
        import io
        from pathlib import Path
        import tempfile
        from unittest.mock import patch
        from zipfile import ZipFile
        import notices
        root = Path(ROOT) / 'notices'
        manifest = notices.check_texts(root)
        lock = manifest['android']
        import hashlib
        runtime = 'lib/arm64-v8a/libpython3.13.so'
        library = 'assets/chaquopy/requirements-common.imy!/charset_normalizer/cd.so'
        lock['nativeSha256'] = {
            runtime: hashlib.sha256(b'\0' + lock['pythonVersion'].encode() + b'\0').hexdigest(),
            library: hashlib.sha256(b'v1').hexdigest(),
        }
        with tempfile.TemporaryDirectory() as d, patch.object(notices, 'check_engine'):
            path = Path(d) / 'sample.apk'
            for change in ('', 'version', 'native', 'extra', 'tamper', 'missing', 'added'):
                with self.subTest(change=change):
                    with ZipFile(path, 'w') as apk:
                        for label in ('common', 'android'):
                            apk.write(root / (label + '.txt'), 'assets/notices/' + label + '.txt')
                        apk.writestr('lib/arm64-v8a/libpanengine.so', b'sample')
                        version = lock['pythonVersion'] if change != 'version' else '0.0.0'
                        apk.writestr('lib/arm64-v8a/libpython3.13.so', b'\0' + version.encode() + b'\0')
                        apk.writestr('assets/chaquopy/build.json', '{"python_version": "3.13"}')
                        for part in ('common', 'arm64-v8a'):
                            buf = io.BytesIO()
                            with ZipFile(buf, 'w') as packages:
                                if part == 'common':
                                    if change != 'missing':
                                        packages.writestr('charset_normalizer/cd.so',
                                                          b'v2' if change == 'tamper' else b'v1')
                                    for item in lock['python']:
                                        packages.writestr(item.replace('==', '-') + '.dist-info/METADATA', b'')
                                elif change == 'native':
                                    packages.writestr('new_library.so', b'')
                            apk.writestr(f'assets/chaquopy/requirements-{part}.imy', buf.getvalue())
                        if change == 'added':
                            apk.writestr('lib/arm64-v8a/libunknown.so', b'v1')
                        if change == 'extra':
                            apk.writestr('assets/chaquopy/requirements-other.imy', b'')
                    if change:
                        with self.assertRaises(ValueError):
                            notices.check_archive(path, manifest)
                    else:
                        notices.check_archive(path, manifest)

    def test_ffmpeg_lock(self):
        data = json.loads(read(ROOT, 'tools', 'ffmpeg.json'))
        self.assertTrue(data['version'])
        for name in ('ffmpeg.exe', 'ffprobe.exe'):
            self.assertRegex(data['sha256'][name], '^[a-f0-9]{64}$')

    def test_release_notes(self):
        """更新窗口照这个结构显示：第一行是署名，第二行是这一端的镜像地址（写裸网址，旧版软件不认 Markdown 链接）"""
        from app import app_update
        path = os.path.join(ROOT, '发布说明', self.version + '.md')
        self.assertTrue(os.path.isfile(path), f'还没写 发布说明/{self.version}.md')
        for platform, tail in (('windows', 'windows-setup.exe'), ('android', 'android.apk')):
            top = app_update.parse_notes(read(path), platform)[0]
            self.assertEqual('', top['title'], '「## 更新内容」下面先写署名和镜像地址，再分「### 新功能」这些组')
            self.assertEqual(2, len(top['items']), top['items'])
            self.assertRegex(top['items'][0], r'^本次更新(?:主要)?由.+完成(?:，.+收尾)?$')
            self.assertTrue(top['items'][1].endswith(f'：{app_update.MIRROR}LinkDownloader-{self.version}-{tail}'), top['items'][1])


if __name__ == '__main__':
    from testkit import CheckedRunner
    unittest.main(testRunner=CheckedRunner)
