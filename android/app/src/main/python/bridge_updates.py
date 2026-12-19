"""解析内核和应用的检查与更新。"""
import errno
import json


# ---------------------------------------------------------------- 解析内核在线更新 / 软件新版本
# 和电脑版共用 app/core_update.py：从 PyPI 下载新版 yt-dlp（和配套的 yt-dlp-ejs），核对 sha256 后
# 放进 App 私有目录；下次启动 App 时优先使用。网站改版导致解析失败时，不用等新的 APK。

def core_info():
    from app import core_update as cu
    # 设置页可能比预加载先查询。与解析器共用首次导入的锁，等自检和必要的回退完成再报告。
    if bridge._core_override:
        bridge._core.yt()
    active = cu.override_active()
    warning = ''
    if not active:
        if bridge._core_override:
            warning = '更新的解析内核未通过自检，已自动回到内置版。可以重新检查更新。'
        elif bridge._core_override_error[0]:
            warning = '更新的解析内核未能启用，已使用内置版。可以重新检查更新。'
    return json.dumps({
        'version': cu.current_version(block=False),
        'bundled': cu.bundled_version() or '',
        # 坏包可能因占用仍在原目录，不能把它当成下次重启可用的新版本。
        'downloaded': (cu.override_version() if active else cu.pending_version()) or '',
        'active': active,
        'error': warning,
    })


def core_latest(channel='stable'):
    """只查 PyPI 上的最新版本号，不下载。channel：stable 稳定版 / nightly 预览版。"""
    from app import core_update as cu
    try:
        new, _ = cu.latest_version(channel=channel)
    except Exception as e:  # noqa: BLE001
        return json.dumps({'ok': False, 'error': bridge._net_error(e)})
    have = cu.pending_version() or cu.current_version(block=False)
    known = have not in ('未知', '（加载中）')
    newer = known and cu._norm(new) > cu._norm(have)
    # uptodate：确实已经是最新的（当前版本查不出来时不算）
    return json.dumps({'ok': True, 'latest': new, 'newer': newer, 'uptodate': known and not newer})


def core_update(callback, channel='stable'):
    """下载最新内核（重启 App 后生效）。callback.on_progress(0~1)。返回 {ok, old, new, updated, pending, error}。"""
    from app import core_update as cu
    try:
        old, new, updated = cu.update_frozen(lambda p: callback.on_progress(float(p)), channel)
    except cu.NeedsNewApp as e:
        return json.dumps({'ok': False, 'error': str(e)}, ensure_ascii=False)
    except Exception as e:  # noqa: BLE001
        return json.dumps({'ok': False, 'error': bridge._net_error(e)})
    return json.dumps({'ok': True, 'old': old, 'new': new, 'updated': updated, 'pending': updated})


def core_reset():
    from app import core_update as cu
    cu.reset_frozen()
    return json.dumps({'ok': True})


def app_check(current):
    """GitHub 上有没有比 current 新的安卓版。返回 {ok, version, page, download, notes, sections, published, size…}
    （见 app_update.parse_release）；没有新版时 version 为空。"""
    from app import app_update
    try:
        rel = app_update.check('android', current)
    except Exception as e:  # noqa: BLE001
        return json.dumps({'ok': False, 'error': bridge._net_error(e)})
    return json.dumps({'ok': True, **(rel or {'version': ''})})


def app_download(rel, folder, callback, mirror=True):
    """应用内更新：下载新版安装包到 folder 并核对（见 app_update.download_package）。rel：app_check 返回的 JSON；
    mirror=False：只从 GitHub 下（上次核对没通过）。返回 {path} 或 {error, cancelled?, bad?}，bad = 核对没通过"""
    from app import app_update, fastdl
    cb = bridge._SafeCallback(callback)
    last = ['']

    def progress(done, total, speed):
        if speed:
            last[0] = ''                # 有数据了：不再显示「正在连接」
        cb.on_progress(done, total, speed, last[0])

    def note(text):
        last[0] = text
        cb.say(text)
    try:
        return json.dumps({'path': app_update.download_package(json.loads(rel), folder, progress, callback.is_cancelled, note, mirror)})
    except InterruptedError:
        return json.dumps({'error': '已取消', 'cancelled': True}, ensure_ascii=False)
    except app_update.BadPackage as e:
        return json.dumps({'error': str(e), 'bad': True}, ensure_ascii=False)
    except fastdl.DownloadFailed as e:
        page = str(e) == fastdl.PAGE_TEXT
        return json.dumps({'error': '收到的是一个网页，不是安装包。公共 Wi-Fi 要先在浏览器里登录，登录好再点「重试」' if page else str(e)}, ensure_ascii=False)
    except Exception as e:  # noqa: BLE001
        if getattr(e, 'errno', None) == errno.ENOSPC:
            return json.dumps({'error': '手机的存储空间不够，安装包存不下。清理一些空间再试'}, ensure_ascii=False)
        if getattr(e, 'code', None):            # urllib 的 HTTPError
            return json.dumps({'error': f'下载地址打不开（HTTP {e.code}）。过一会儿再试，或者用浏览器下载'}, ensure_ascii=False)
        return json.dumps({'error': bridge._net_error(e)}, ensure_ascii=False)


# 定义完成后再取共享入口，单独导入本模块也不会拿到一半的定义。
import android_bridge as bridge  # noqa: E402
