"""排队选择、下载、续传与重试。"""
import json
import os
import re
import threading
import time
import parse_results as results
from parse_results import _choice


# 下到一半停下来的（暂停、流量保护、一直连不上）：临时文件夹 → (在下第几个候选, 跳过了哪几片)。接着下时从这里继续
_halfway = {}


def download(key, index, out_dir, callback, want_subs=True, pick=''):
    """下载这次解析中选定的各条流到 out_dir（需要时再下字幕）。
    pick：图文帖只下这几张（「1,3,7」，第几张从 1 起；空 = 全部）

    callback（Kotlin 对象）需要有：
      on_progress(done_bytes: long, total_bytes: long, speed: long, stage: str)
      is_cancelled() -> bool
    抖音和重启恢复的任务固定所选档位。其他视频失败时优先换同清晰度的下载方式，再降一档。
    返回 JSON：{files, subs, title, tag, index, fallback, ext, nodes, note} 或 {error}
      tag / index：实际下载的格式；fallback：换了格式时，原来选的清晰度；note：要告诉用户的话（「服务器上缺了 2 小段视频…」）
    """
    from app import fastdl
    core = bridge._core
    callback = _SafeCallback(callback)
    info, options, index = results.selection(key, index)
    if not info:
        return json.dumps({'error': '所选格式已失效，请重新解析'}, ensure_ascii=False)
    opt = options[index]
    os.makedirs(out_dir, exist_ok=True)
    if opt.kind == 'gallery':
        chosen = tuple(int(x) for x in str(pick or '').split(',') if x.strip().isdigit()) or None
        try:
            files, numbers = _download_gallery(info, opt, out_dir, callback, chosen)
        except _Cancelled:
            return json.dumps({'error': '已取消', 'cancelled': True}, ensure_ascii=False)
        except Exception as e:  # noqa: BLE001
            return json.dumps({'error': core.friendly_error(e)[0]}, ensure_ascii=False)
        return json.dumps({'files': files, 'numbers': numbers, 'gallery': True, 'subs': [], 'title': info.get('title') or info.get('id'),
                           'tag': opt.tag, 'index': index, 'choice': _choice(opt), 'fallback': '', 'nodes': [],
                           'ext': os.path.splitext(files[0])[1].lstrip('.') or 'jpg',
                           'count': len(info.get('vd_gallery') or []),     # 帖子里一共几张
                           'images': len(chosen) if chosen else len(info.get('vd_gallery') or [])},
                          ensure_ascii=False)
    cands = [opt] if _fixed_quality(info) else [opt] + _fallback_options(options, opt)
    left = _halfway.pop(out_dir, None)
    i, frag = left if left and _half_done(out_dir) else (0, core.fragfix.FragState())       # 分片下载里哪几片下不下来，见 app/fragfix.py
    first_error = None          # 换了别的清晰度也都不行时，告诉用户的是最先选的那个为什么不行
    reparsed = 0
    got = -1                    # 一共下到过多少。又下到了新的数据，下面这几个就重新算：
    idle = tries = stuck = since = 0        # 重新解析过几次；连不上、等了几次；其中网络是好的有几次；从什么时候开始的
    while i < len(cands):
        cand = cands[i]
        frag.next_round()
        try:
            if callback.is_cancelled():
                raise _Cancelled()
            files, nodes = bridge._download_option(info, cand, out_dir, callback, frag, plain=stuck > 1)
        except _Cancelled:
            _halfway[out_dir] = i, frag
            return json.dumps({'error': '已取消', 'cancelled': True}, ensure_ascii=False)
        except fastdl.ChangedPart:
            return json.dumps({'error': '原来的进度无法核实，请确认后重新下载。', 'restart': True}, ensure_ascii=False)
        except Exception as e:  # noqa: BLE001
            now = time.monotonic()
            if callback.top > got:
                idle = 0 if callback.top else idle
                got, tries, stuck, since = callback.top, 0, 0, now
            why = None                      # 地址过期了，重新解析又没成功：为什么
            if (isinstance(e, fastdl.ChangedStream) or _EXPIRED_RE.search(str(e))) and not idle and reparsed < 20:
                callback.say('下载地址过期，重新解析')
                try:
                    new = bridge._refresh_info(key, cand, callback, True)
                except _Cancelled:
                    _halfway[out_dir] = i, frag
                    return json.dumps({'error': '已取消', 'cancelled': True}, ensure_ascii=False)
                except Exception as x:  # noqa: BLE001
                    why = x
                else:
                    idle, reparsed = 1, reparsed + 1
                    info = results.video(key)[0] or info      # 这个清晰度没有了的话，换别的清晰度也要用新地址
                    if new is not None:
                        continue            # 同一个格式用新地址再下：已经下了的部分留着，接着下
            if frag.can_skip():
                continue                    # 就差几片一直下不下来：再来一轮，还是不行就跳过它们（和电脑版一样）
            half = _half_done(out_dir)
            # 换网络时地址失效，重新解析的这一下又没连上：别的清晰度的地址多半也失效了，等网络好了再来
            lost = why is not None and _try_later(why, half)
            if lost or frag.offline or not frag.dead and _try_later(e, half):
                # 断网、换了网络（连回 Wi-Fi 时 VPN 往往还没连好）、服务器一时忙不过来：等一会儿接着下，已经下好的不重下。
                # 马上换别的清晰度也一样连不上，还会把已经下好的清掉（2026-12-12 在一加上碰到过：连回 Wi-Fi 后从头下）。
                # 网络是好的、就是这个清晰度的文件给不出来（下一个候选的服务器有回应）：连着几次都这样才换
                e = why if lost else e
                # （重新解析没连上时，已经下了一半的不换：HLS / DASH 问到的只是列表，列表给、分片不给的也有）
                stuck = stuck + 1 if not (lost and half) and _answers(info, cands[min(i + 1, len(cands) - 1)], callback, not lost) else 0
                if stuck < (5 if half else 3):
                    if now - since > bridge._NET_WAIT:
                        _halfway[out_dir] = i, frag         # 已经下好的留着，点「重试」接着下
                        first_error = e
                        break
                    callback.say(f'{core.retry_reason(str(e))}，等一会儿接着下' if 'HTTP Error' in str(e) else '网络没有反应，正在重新连接')
                    end = time.monotonic() + core._retry_sleep(tries)
                    while time.monotonic() < end and not callback.is_cancelled():
                        time.sleep(0.2)
                    tries += 1
                    continue
            elif why is not None and half:
                # 网站不肯再给地址（YouTube 要验证「不是机器人」、登录失效了）：换清晰度也一样，已经下好的留着，处理好了点「重试」接着下
                _halfway[out_dir] = i, frag
                first_error = why
                break
            if half and i + 1 < len(cands) and not _answers(info, cands[i + 1], callback, False):
                _halfway[out_dir] = i, frag         # 下一档也给不出来：换了也是白换，已经下好的留着
                first_error = first_error or why or e
                break
            idle = 1 if why is not None else idle       # 别的清晰度不用再去解析一遍
            first_error = first_error or why or e
            if len(cands) == 1:
                _halfway[out_dir] = i, frag
            i += 1
            if i < len(cands):
                _clear_dir(out_dir)
                callback.restart(f'换成 {cands[i].tag} 重试')
                frag, got, tries, stuck = core.fragfix.FragState(), -1, 0, 0
            continue
        if info.get('extractor_key') == 'Twitter':
            from app import extractors
            for f in files:
                if f.lower().endswith('.mp4'):
                    extractors.fix_mp4_ctts(f)          # X 的文件有一处格式错误，安卓系统整个文件都不认
        subs = bridge._download_subs(info, cand, out_dir, callback, sum(os.path.getsize(f) for f in files)) if want_subs and cand.kind == 'video' else []
        ext = os.path.splitext(files[0].removesuffix('.part'))[1].lstrip('.') if len(files) == 1 else bridge._merged_ext(info, cand)
        return json.dumps({'files': files, 'subs': subs, 'title': info.get('title') or info.get('id'),
                           'tag': cand.tag, 'index': options.index(cand), 'choice': _choice(cand),
                           'fallback': opt.tag if cand is not opt else '',
                           'note': '；'.join(filter(None, (frag.note(info.get('duration')), callback.extra_note))),
                           'ext': ext or 'mp4', 'nodes': nodes, 'extractAudio': cand.convert == 'm4a',
                           **({'gif': cand.limit} if cand.convert == 'gif' else {})}, ensure_ascii=False)
    return json.dumps({'error': core.friendly_error(first_error, info.get('webpage_url'))[0]}, ensure_ascii=False)


def _fixed_quality(info):
    return info.get('extractor_key') == 'DouyinShare' or info.get('_vd_restored')


class _Cancelled(Exception):
    pass



def _try_later(e, half=True):
    """等一会儿可能就好的：断网、连不上、传到一半断开、服务器一时忙不过来（5xx、429）。服务器明确拒绝的、不支持分段的不算。
    half：已经下了一部分（这时候证书不对，多半是连上了要登录的公共 Wi-Fi）"""
    from app import fastdl
    from yt_dlp.networking.exceptions import CertificateVerifyError, HTTPError, TransportError
    for _ in range(12):         # 从外往里看，第一个说得清的为准：再里面的可能是之前的另一个错（在处理 403 的时候又断网了）
        if e is None or isinstance(e, fastdl.RangeUnsupported):
            return False
        code = e.status if isinstance(e, HTTPError) else int((re.search(r'HTTP Error (\d{3})', str(e)) or (0, 0))[1])
        if code:
            return code >= 500 or code == 429
        if isinstance(e, CertificateVerifyError):
            return half
        # yt-dlp 自己重试完了报的错里没有原来的异常，只有一句「Giving up after 10 retries」
        if isinstance(e, (TransportError, fastdl.DownloadFailed, ConnectionError, TimeoutError)) or 'Giving up after' in str(e):
            return True
        inner = getattr(e, 'exc_info', None)        # yt-dlp 的 DownloadError：真正的原因在这里面
        e = e.__cause__ or (inner[1] if isinstance(inner, tuple) and len(inner) > 1 else None) or e.__context__
    return False


def _answers(info, opt, callback, refused=True):
    """网络是不是通的：问一下这个格式的地址，服务器有回应就算；公共 Wi-Fi 的登录网页、服务器出错（5xx）不算。
    refused：明确拒绝的（403 之类）算不算有回应"""
    from app import fastdl
    from yt_dlp.networking.exceptions import HTTPError
    core = bridge._core
    f = next((f for f in info.get('formats') or [] if opt.streams and f.get('format_id') == opt.streams[0][0]), {})
    url = f.get('url') or f.get('manifest_url')
    if not url:
        return False
    try:
        with core.new_ydl(dict(core.base_options(bridge._settings(), core._Logger()), socket_timeout=10)) as ydl:
            # 不写 Range：有的服务器看到它就断开，那样的要换成单连接才下得动（plain）
            r = fastdl.connect(core.ydl_opener(ydl), url, _headers(info, f), callback.is_cancelled)
            # 疑似网页登录时还要读正文，这一步也可能一直没响应。
            with fastdl.InterruptibleResponse(r, callback.is_cancelled) as reader:
                return not fastdl.got_page(reader)
    except HTTPError as e:
        return refused and e.status < 500 and e.status != 429
    except Exception:  # noqa: BLE001 - 连不上；点了取消的，回到上面马上就停
        return False


def _half_done(out_dir):
    """临时文件夹里有没有已经下好的数据（多连接下载的文件一开始就是完整大小，要看进度文件）"""
    from app import fastdl
    names = os.listdir(out_dir) if os.path.isdir(out_dir) else []
    for n in names:
        if n == '.job-owner' or n.endswith('.vdready'):
            continue
        p = os.path.join(out_dir, n)
        if n + '.vdstate' in names:
            if fastdl.saved_progress(p, p + '.vdstate')[0] > 0:
                return True
        elif not n.endswith(('.vdstate', '.tmp', '.ytdl')) and os.path.isfile(p) and os.path.getsize(p) > 0:
            return True
    return False


def _on_disk(fid, out_dir):
    """这一路已经下好了多少字节：接着下时，还没连上之前也要照原来的进度显示"""
    from app import fastdl
    names = os.listdir(out_dir) if os.path.isdir(out_dir) else []
    size = 0
    for n in names:
        p = os.path.join(out_dir, n)
        if any(f'.{x}.' in n for x in {str(fid), _safe_fid(fid)}) and not n.endswith(('.vdstate', '.vdready', '.tmp', '.ytdl')):
            size += fastdl.saved_progress(p, p + '.vdstate')[0] if n + '.vdstate' in names else os.path.getsize(p)
    return size


# 下载地址过期（403 / 404 / 410 / expired，有的网站改成给一个网页）：暂停后隔很久（比如等连上 Wi-Fi）再继续时最常见
_EXPIRED_RE = re.compile(r'HTTP Error 4(?:03|04|10)|(?<!certificate has )expired|收到的是一个网页|分片和上次的对不上', re.I)


def _refresh_info(key, opt, callback, strict=False):
    """下载地址过期：用原网址重新解析，换上新的下载地址（和电脑版 core 的 _reparse 一样），存回 _infos。
    标题、ID 这些沿用原来的，文件名不变，才能接着已经下了一半的文件下；格式列表也沿用原来的（格式 ID 是网站给的，不会变），
    界面上记着的选项序号照样能用。这个格式在新的解析结果里还在就返回新 info，没有了、解析不了返回 None。
    strict：没解析成时抛出原因（断网，还是网站不给），点了取消抛 _Cancelled"""
    core = bridge._core
    from app import fastdl
    old, options = results.video(key)
    url = old and (old.get('webpage_url') or old.get('original_url'))
    if not url:
        return None
    try:
        o = core.base_options(bridge._settings(), core._Logger())
        o['writesubtitles'] = True          # 和解析时一样把字幕列表也取回来（不会下载）
        new = core.yt().YoutubeDL.sanitize_info(fastdl.cancellable(
            lambda: core.extract(o, url, again=lambda _text: not callback.is_cancelled()), callback.is_cancelled), True)
        if new.get('_type') == 'playlist' or not new.get('formats'):
            return None
        if _fixed_quality(old):
            from app.history import video_key
            from bridge_resume import _signature
            if video_key(new) != video_key(old):
                return None
            new, fresh = bridge._phone_options(new)
            if not any(_signature(new, o) == _signature(old, opt) for o in fresh):
                return None
            new['_vd_restored'] = old.get('_vd_restored', False)
        else:
            new, _ = bridge._phone_options(new)
        new.update({k: old[k] for k in core._IDENTITY_KEYS if k in old})
    except fastdl.Cancelled:
        if strict:
            raise _Cancelled() from None
        return None
    except Exception:  # noqa: BLE001
        if strict:
            raise
        return None
    have = {f.get('format_id') for f in new['formats']}
    # 新的里没有的格式留着旧的：界面上的选项还能点，再过期时再解析一次，说不定又有了
    new['formats'] += [f for f in old.get('formats') or [] if f.get('format_id') not in have]
    if not results.refresh(key, new, options):
        return None
    return new if all(fid in have for fid, _ in opt.streams) else None


def _download_gallery(info, opt, out_dir, callback, pick=None):
    """图文：几张图同时下到 out_dir（「标题_01.jpg」…，实况视频和它那张图同名；帖子只有一张图时就叫「标题.jpg」）。
    pick：只下这几张（保留原来的序号）。
    扩展名按文件真实格式纠正（core.fetch_file）。返回文件列表；取消抛 _Cancelled，有文件下载失败抛第一个错误。"""
    from concurrent.futures import ThreadPoolExecutor

    from yt_dlp.utils import sanitize_filename
    core = bridge._core
    jobs = core.gallery_files(info, opt.format in ('gallery+live', 'gallery+motion'), pick, bridge._codec_pref)
    if not jobs:
        raise RuntimeError('这个图文里没有找到图片')
    title = info.get('title') or info.get('id') or 'image'
    short = sanitize_filename(title)[:40].strip(' .') or 'image'
    total = len(info.get('vd_gallery') or []) or len(jobs)
    width = max(2, len(str(total)))
    paths = [os.path.join(out_dir, f'{short}.{ext}' if len(jobs) == 1 and total == 1 else f'{short}_{i:0{width}d}.{ext}')
             for i, _u, _h, ext, _live in jobs]
    n = len(jobs)
    lock = threading.Lock()
    got = {'bytes': 0, 'done': 0, 'last': 0.0}
    results, errors = [None] * n, []
    t0 = time.monotonic()

    def report(force=False):
        now = time.monotonic()
        if not force and now - got['last'] < 0.3:
            return
        got['last'] = now
        total = got['bytes'] * n // got['done'] if got['done'] else 0      # 按已下好的平均大小估算
        callback.on_progress(got['bytes'], total, got['bytes'] / max(now - t0, 0.5), f'{got["done"]}/{n} 个文件')

    def on_bytes(k):
        with lock:
            got['bytes'] += k
        report()

    with core.new_ydl(core.base_options(bridge._settings(), core._Logger())) as ydl:
        def one(i):
            _idx, urls, headers, _ext, _live = jobs[i]
            _size, final = core.fetch_file(ydl, urls, headers, paths[i], on_bytes, callback.is_cancelled)
            with lock:
                got['done'] += 1
                results[i] = final
            report(force=True)

        report(force=True)
        with ThreadPoolExecutor(max_workers=4) as pool:
            for fut in [pool.submit(one, i) for i in range(n)]:
                try:
                    fut.result()
                except core._Stopped:
                    pass
                except Exception as e:  # noqa: BLE001 - 一张失败不影响别的，最后报第一个错误
                    errors.append(e)
    if callback.is_cancelled():
        raise _Cancelled()
    if errors:
        raise errors[0]
    if opt.format == 'gallery+motion':
        numbers = []
        results = _join_motion(jobs, results, numbers)
    else:
        numbers = [job[0] for job in jobs]
    return results, numbers


def _phone_brand():
    """手机品牌：各家相册认的动态照片标记不一样"""
    try:
        from android.os import Build
        return Build.MANUFACTURER or Build.BRAND or ''
    except ImportError:         # 在电脑上跑测试
        return ''


def _as_jpeg(path):
    """动态照片里的照片必须是 JPEG。网站给的是 WebP / HEIC，或者 JPEG 的地址刚好没连上、用了备用的 WebP 地址（抖音，2026-12 在一加上碰到过）：
    用系统自带的解码另存一份 JPEG。返回 JPEG 的路径；转不了就原样返回"""
    try:
        with open(path, 'rb') as f:
            if f.read(3) == b'\xff\xd8\xff':
                return path
        from android.graphics import BitmapFactory
        from java import jclass
        from java.io import FileOutputStream
    except (OSError, ImportError):      # 读不了；在电脑上跑测试
        return path
    dest = path + '.jpg'
    try:
        bmp = BitmapFactory.decodeFile(path)
        if bmp is not None:
            out = FileOutputStream(dest)
            try:
                done = bmp.compress(jclass('android.graphics.Bitmap$CompressFormat').JPEG, 95, out)
            finally:
                out.close()
                bmp.recycle()
            if done:
                return dest
    except Exception as e:  # noqa: BLE001 - 图太大、系统解不开
        print(f'图片没有转成 JPEG：{e}')
    if os.path.exists(dest):
        os.remove(dest)
    return path


def _join_motion(jobs, files, numbers=None):
    """实况图的照片和视频合成动态照片（motion_photo.py）。实在合不成的还是两个文件，都留着"""
    from app import motion_photo
    photo, out = {}, []
    for job, path in zip(jobs, files):
        if not job[4]:
            photo[job[0]] = len(out)
        elif job[0] in photo:
            k = photo[job[0]]
            dest = os.path.splitext(out[k])[0] + motion_photo.SUFFIX
            jpg = bridge._as_jpeg(out[k])
            try:
                motion_photo.join(jpg, path, dest, style=motion_photo.style_for(_phone_brand()))
            except (ValueError, OSError) as e:
                print(f'没有合成动态照片：{e}')
                if jpg != out[k]:
                    os.remove(jpg)
            else:
                for p in {jpg, out[k], path}:
                    os.remove(p)
                out[k] = dest
                continue
        out.append(path)
        if numbers is not None:
            numbers.append(job[0])
    return out


def _fallback_options(options, opt, limit=2):
    """备选格式：同类型（视频/音频）；同清晰度的其他下载方式优先，其次比它低的清晰度从高到低。"""
    # 预览可能只是一段短片。正片和预览即使分辨率相同或都未知，也不能互换。
    if opt.preview:
        return []
    options = [o for o in options if not o.preview]
    same = [o for o in options if o is not opt and o.kind == opt.kind and o.res == opt.res]
    lower = sorted((o for o in options if o is not opt and o.kind == opt.kind and 0 < o.res < (opt.res or 1 << 30)),
                   key=lambda o: -o.res)
    seen, out = set(), []
    for o in same + lower:
        if tuple(o.streams) not in seen and tuple(o.streams) != tuple(opt.streams):
            seen.add(tuple(o.streams))
            out.append(o)
    return out[:limit]


def _clear_dir(path):
    import shutil
    for name in os.listdir(path):
        if name == '.job-owner':
            continue
        full = os.path.join(path, name)
        try:
            shutil.rmtree(full) if os.path.isdir(full) else os.remove(full)
        except OSError:
            pass


def _download_option(info, opt, out_dir, callback, frag=None, plain=True):
    """下载一个格式选项的各条流。返回 (文件列表, 节点列表)；取消抛 _Cancelled，失败抛原始异常。
    frag：分片下载（HLS / DASH）里哪几片下不下来（core.fragfix.FragState）
    plain：多连接一点都下不到时，要不要换 yt-dlp 的单连接（很慢）从头下。只是断网的话不换：等网络好了还用多连接"""
    core = bridge._core
    from app import fastdl
    s = bridge._settings()
    files, nodes = [], []
    streams = opt.streams
    fmts = {f.get('format_id'): f for f in info.get('formats') or []}
    # 没写大小的声音（HLS 里单独放的）先按 128 kbps 估：不然画面下完显示 100%，声音一开始又退回去
    totals = {fid: est or (int(16000 * (info.get('duration') or 0)) if (fmts.get(fid) or {}).get('vcodec') == 'none' else 0)
              for fid, est in streams}
    done = {fid: _on_disk(fid, out_dir) for fid, _ in streams}
    last = [0.0]
    data_at = [0.0]         # 上次收到数据的时间
    nodes_known = {}        # B站 各个节点测出来的速度：画面和声音在同一批节点上，测一遍就行

    def stage_of(fid):
        ids = [f for f, _ in streams]
        idx = ids.index(fid) + 1 if fid in ids else 1
        return f'{"视频" if idx == 1 else "音频"} {idx}/{len(streams)}' if len(streams) > 1 else ''

    def hook(d):
        if callback.is_cancelled():
            raise core.yt().DownloadCancelled()
        fid = (d.get('info_dict') or {}).get('format_id')
        if d.get('status') == 'downloading':
            now = time.monotonic()
            if (d.get('downloaded_bytes') or 0) > done.get(fid, 0):
                data_at[0] = now
            done[fid] = d.get('downloaded_bytes') or 0
            totals[fid] = d.get('total_bytes') or d.get('total_bytes_estimate') or totals.get(fid) or 0
            if now - last[0] < 0.3:
                return
            last[0] = now
        elif d.get('status') == 'finished':
            done[fid] = totals[fid] = d.get('total_bytes') or d.get('downloaded_bytes') or done.get(fid, 0)
        else:
            return
        callback.on_progress(sum(done.values()), sum(totals.values()), d.get('speed') or 0, stage_of(fid))

    for fid, _ in streams:
        # 直链（绝大多数网站）：多连接分段 + 测速看门狗；B站 先测速挑官方节点
        f = fmts.get(fid) or {}
        if _is_direct(f):
            def on_prog(d_, t_, sp, fid=fid):
                done[fid] = d_
                if t_:
                    totals[fid] = t_
                callback.on_progress(sum(done.values()), sum(totals.values()), sp, stage_of(fid))
            try:
                path, node = _fast_download(info, f, fid, out_dir, callback, on_prog, nodes_known,
                                            lambda text: callback.on_progress(sum(done.values()), sum(totals.values()), 0, text))
                files.append(path)
                nodes.append(node)
                continue
            except fastdl.Cancelled:
                raise _Cancelled() from None
            except Exception as e:  # noqa: BLE001 - 加速下载失败：交给 yt-dlp 再试一次
                part = _fast_path(info, f, fid, out_dir) + '.part'
                if _fixed_quality(info) or isinstance(e, fastdl.ChangedPart):
                    raise
                if (_EXPIRED_RE.search(str(e)) and os.path.exists(part + '.vdstate')
                        or (_on_disk(fid, out_dir) or not plain) and _try_later(e, _half_done(out_dir))):
                    raise           # 地址过期、断网、服务器忙：交给 download() 换新地址 / 等一会儿，接着下，不从头下
                # yt-dlp 从头下，也用 .part：留着加速下载的半截文件（已经补成完整大小），它会当成快下完了
                for p in (part, part + '.vdstate', part + '.vdstate.tmp'):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
                done[fid] = 0
        if not any(done.values()):
            callback.on_progress(0, 0, 0, '正在连接')
        logger = core._Logger()

        def on_retry(text, n, total):
            if callback.is_cancelled():         # 一直收不到数据时没有进度回调，暂停 / 取消靠这里停下来
                raise core.yt().DownloadCancelled
            if time.monotonic() - data_at[0] > 2:       # 别的分片还在下的时候不显示（一闪而过）
                callback.on_progress(sum(done.values()), sum(totals.values()), 0,
                                     f'{core.retry_reason(text)}，正在重试（{n}/{total}）')
        logger.on_retry = on_retry
        o = core.base_options(s, logger)
        o.update({'format': fid, 'outtmpl': {'default': os.path.join(out_dir, f'%(id)s.{fid}.%(ext)s')},
                  'progress_hooks': [hook], 'continuedl': True, 'concurrent_fragment_downloads': min(bridge._connections, 16), 'vd_frag': frag,
                  'vd_cancel_http': callback.is_cancelled})
        try:
            with core.new_ydl(o) as ydl:
                r = ydl.process_ie_result(dict(info), download=True)
        except (core.yt().DownloadCancelled, fastdl.Cancelled):
            raise _Cancelled() from None
        path = (r.get('requested_downloads') or [{}])[0].get('filepath') or r.get('filepath')
        if not path or not os.path.exists(path):
            raise RuntimeError('下载结束但没有找到文件')
        with open(path, 'rb') as fh:
            page = fastdl.is_page(fh.read(512))
        if page:
            os.remove(path)         # yt-dlp 的单连接不看内容，登录网页也当成视频存下来
            raise fastdl.DownloadFailed(fastdl.PAGE_TEXT)
        core.fragfix.strip_id3(path)
        files.append(path)
    return files, nodes


class _SafeCallback:
    """Python → Kotlin 的进度回调做类型保护。

    Kotlin 端是 on_progress(Long, Long, Long, String)，Chaquopy 不会把小数自动转成整数；
    yt-dlp 不同下载方式汇报的数值类型不统一（如 HLS 的 total_bytes_estimate 是小数），
    这里统一转成整数。进度回调本身出错也不影响下载，只有「用户取消」会让下载停下。
    """

    def __init__(self, cb):
        self._cb = cb
        self.extra_note = ''
        self.top = 0            # 下到过多少字节
        self._now = (0, 0)

    @staticmethod
    def _int(x):
        try:
            return max(0, int(x or 0))
        except (TypeError, ValueError, OverflowError):
            return 0

    def on_progress(self, done, total, speed, stage=''):
        self._now = self._int(done), self._int(total)
        self.top = max(self.top, self._now[0])
        try:
            self._cb.on_progress(*self._now, self._int(speed), str(stage or ''))
        except Exception:  # noqa: BLE001 - 进度显示失败不能拖垮下载
            pass

    def say(self, text):
        """进度不变，只说一句话"""
        self.on_progress(*self._now, 0, text)

    def restart(self, text):
        """换了一个清晰度，从头下"""
        self.top = 0
        self.on_progress(0, 0, 0, text)

    def on_retry(self, text):
        """只下载一段时连不上、正在重试（进度由 Kotlin 那边算，这里只给一句话）"""
        try:
            self._cb.on_retry(str(text))
        except Exception:  # noqa: BLE001
            pass

    def is_cancelled(self):
        try:
            return bool(self._cb.is_cancelled())
        except Exception:  # noqa: BLE001
            return False


def _is_direct(f):
    """单个文件的直链（不是 HLS/DASH 分片），可以用多连接分段下载。"""
    return bool(f.get('url')) and (f.get('protocol') or 'https') in ('http', 'https') and not f.get('fragments')


def _headers(info, f=None):
    h = (f or {}).get('http_headers') or info.get('http_headers') or {}
    return {k: v for k, v in h.items() if k.lower() not in ('cookie', 'range')}


def _safe_fid(fid):
    return re.sub(r'[^\w.-]+', '_', str(fid))


def _fast_path(info, f, fid, out_dir):
    return os.path.join(out_dir, f'{_safe_fid(info.get("id") or "video")}.{_safe_fid(fid)}.{_safe_fid(f.get("ext") or "mp4")}')


def _fast_download(info, f, fid, out_dir, callback, on_prog, known, say):
    """known：各个下载节点的速度（测过的记在里面）；say(话)：还没有数据的时候在卡片上说一声。
    私有队列直接读带凭据的 .part，不要求手机允许硬链接，也不再复制一份大文件。
    兼容旧队列已经改名的文件。没有完成凭据时只能按 .vdstate 核实续传。"""
    from urllib.parse import urlparse

    from app import fastdl
    core = bridge._core
    path = _fast_path(info, f, fid, out_dir)
    bound = os.path.isfile(os.path.join(out_dir, '.job-owner'))
    from bridge_resume import completed, remember_completed, resource
    part = path + '.part'
    if bound and os.path.lexists(part + '.vdready'):
        if (os.path.lexists(path) or os.path.lexists(path + '.vdready') or os.path.lexists(part + '.vdstate')
                or not completed(part, info, f, fid)):
            raise fastdl.ChangedPart()
        size = os.path.getsize(part)
        on_prog(size, size, 0)
        return part, ''
    if os.path.lexists(path):
        if bound and (os.path.lexists(part) or not completed(path, info, f, fid)):
            raise fastdl.ChangedPart()
        size = os.path.getsize(path)
        on_prog(size, size, 0)
        return path, ''
    if bound and os.path.lexists(path + '.vdready'):
        raise fastdl.ChangedPart()
    had, total = fastdl.saved_progress(part, part + '.vdstate')
    if had:
        on_prog(had, total, 0)          # 接着下：还没连上之前，进度也从原来的地方开始显示
    with core.new_ydl(core.base_options(bridge._settings(), core._Logger())) as ydl:
        opener = core.ydl_opener(ydl)
        headers = dict(_headers(info, f), **{'Accept-Encoding': 'identity'})
        urls = f.get('url_candidates') or [f['url']]
        if len(urls) > 1 and not known:
            say('挑选最快的下载节点')
        urls = fastdl.rank_urls(urls, headers, opener, is_cancelled=callback.is_cancelled, known=known)
        if f.get('vd_verified_url'):
            urls = [f['vd_verified_url'], *urls]
        if not known:
            say('正在连接')
        # YouTube 一次要太大一段会被限速：yt-dlp 给的分块大小（http_chunk_size，10MB）就是每次请求最多要多少
        chunk = (f.get('downloader_options') or {}).get('http_chunk_size') or 0
        restored = bool(info.get('_vd_restored'))
        transfer = fastdl.FastDownloader(urls, headers, part, opener, on_progress=on_prog, is_cancelled=callback.is_cancelled,
                              resource=resource(info, fid) if bound else None, bind_part=bound, restored=restored,
                              # 与电脑版一致。开局只用实测首选，出错或卡住时仍可切换备用节点。
                              spread=1,
                              on_verify=lambda: say('正在核对已下载部分，可能额外使用流量'),
                              expected_size=f.get('filesize') if info.get('extractor_key') == 'DouyinShare' else None,
                              connections=bridge._connections, max_request=chunk, state_path=part + '.vdstate', adopt_partial=not (bound or restored),
                              on_stall=lambda: say('网络没有反应，正在重新连接'),
                              total_hint=f.get('filesize') or f.get('filesize_approx') or 0)
        transfer.run()
    if bound:
        transfer.check_part()
        if os.path.lexists(path) or os.path.lexists(path + '.vdready'):
            raise fastdl.ChangedPart()
        if info.get('extractor_key') == 'Twitter' and path.lower().endswith('.mp4'):
            # 修正容器会改变修改时间，必须在记录完成凭据之前完成。
            from app import extractors
            extractors.fix_mp4_ctts(part)
            transfer.check_part()
        remember_completed(part, info, f, fid, transfer.part_id)
        path = part
    else:
        os.replace(part, path)
    return path, urlparse(urls[0]).hostname or ''


# 定义完成后再取共享入口，单独导入本模块也不会拿到一半的定义。
import android_bridge as bridge  # noqa: E402
