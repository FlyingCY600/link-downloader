"""系统 WebView 的脚本引擎。"""


# ---------------------------------------------------------------- YouTube 的 JS 验证（用手机系统自带的 V8 引擎）
# 电脑版靠 Node.js 解 YouTube 的 JS 验证；手机上没有 Node.js，改用系统 WebView 的 V8（Kotlin 端 JsEngine）。
# 没有它时，YouTube 登录后会「找不到视频格式」，不登录时部分格式也会缺失。

# 系统的 JS 引擎里只有语言本身，没有浏览器 / Node 提供的函数，验证脚本用到的要自己补：
# console.log 用来输出结果；structuredClone（复制一个对象）是 yt-dlp-ejs 0.9.0（2026-12）开始用的。
_V8_HEAD = '''var __vd_out = null;
globalThis.console = {log: function (s) { __vd_out = String(s); }, error: function () {}, warn: function () {},
  info: function () {}, debug: function () {}};
if (typeof structuredClone === "undefined") globalThis.structuredClone = function (value) {
  const seen = new Map();
  const copy = function (x) {
    if (typeof x === "function" || typeof x === "symbol") throw new Error("DataCloneError");
    if (x === null || typeof x !== "object") return x;
    if (seen.has(x)) return seen.get(x);
    let out;
    const keep = function (o) { seen.set(x, o); return o; };
    if (Array.isArray(x)) { out = keep(new Array(x.length)); for (const k of Object.keys(x)) out[k] = copy(x[k]); return out; }
    if (x instanceof Date) return keep(new Date(x.getTime()));
    if (x instanceof RegExp) return keep(new RegExp(x.source, x.flags));
    if (x instanceof Map) { out = keep(new Map()); x.forEach(function (v, k) { out.set(copy(k), copy(v)); }); return out; }
    if (x instanceof Set) { out = keep(new Set()); x.forEach(function (v) { out.add(copy(v)); }); return out; }
    if (x instanceof ArrayBuffer) return keep(x.slice(0));
    if (ArrayBuffer.isView(x)) return keep(new x.constructor(x.buffer.slice(x.byteOffset, x.byteOffset + x.byteLength)));
    out = keep({});
    for (const k of Object.keys(x)) out[k] = copy(x[k]);
    return out;
  };
  return copy(value);
};
'''


def v8_script(stdin):
    """给系统 JS 引擎执行的完整脚本：补上缺的函数 + yt-dlp 的验证脚本 + 把 console.log 的内容当结果返回"""
    return _V8_HEAD + stdin + '\n;__vd_out;'


def set_js_engine(engine):
    """App 启动时由 Kotlin 传入 JsEngine（需要有 evaluate(code) -> str 和 available() -> bool）。"""
    bridge._js_engine = engine
    _register_v8_provider()


def _register_v8_provider():
    # PyBridge.init 在后台预加载前就会注册 V8。先让更新包走与解析器相同的自检和回退，
    # 再从最终选定的内核导入注册接口。没有更新时保留原来的延迟加载。
    if bridge._core_override:
        bridge._core.yt()
    from yt_dlp.extractor.youtube.jsc._builtin.ejs import EJSBaseJCP
    from yt_dlp.extractor.youtube.jsc.provider import (
        JsChallengeProviderError,
        register_preference,
        register_provider,
    )
    if globals().get('_V8_REGISTERED'):
        return

    class _RuntimeInfo:
        name, path, version, version_tuple, supported = 'android-v8', '', '1', (1,), True

    @register_provider
    class AndroidV8JCP(EJSBaseJCP):
        PROVIDER_NAME = 'android-v8'
        JS_RUNTIME_NAME = 'android-v8'
        PROVIDER_VERSION = '1.0'
        BUG_REPORT_LOCATION = '链接解析下载器'

        @property
        def runtime_info(self):
            return _RuntimeInfo()

        def is_available(self):
            try:
                return self._available and bridge._js_engine is not None and bool(bridge._js_engine.available())
            except Exception:  # noqa: BLE001
                return False

        def _run_js_runtime(self, stdin, /):
            try:
                out = bridge._js_engine.evaluate(v8_script(stdin))
            except Exception as e:  # noqa: BLE001
                raise JsChallengeProviderError(f'手机 JS 引擎执行失败：{e}') from e
            if not out:
                raise JsChallengeProviderError('手机 JS 引擎没有返回结果')
            return str(out)

    @register_preference(AndroidV8JCP)
    def _preference(provider, requests):
        return 1000

    globals()['_V8_REGISTERED'] = True


# 定义完成后再取共享入口，单独导入本模块也不会拿到一半的定义。
import android_bridge as bridge  # noqa: E402
