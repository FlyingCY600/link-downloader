"""未完成任务的保存与恢复：排队 / 下载中 / 暂停和失败的任务写进 tasks.json，下次启动保留失败状态，其他任务恢复为「已暂停」。

文件里只留断点续传要用的内容：
- 不写登录 Cookie（yt-dlp 会把和视频地址同域名的 Cookie 放进每个格式的 cookies 字段和请求头里）。
  恢复后的下载从加密保存的登录信息里重新取 Cookie；网站临时发的 Cookie 丢了的话，下载报 403 时会自动重新解析一次。
- 只留选中的那几条流、会用到的自动字幕。YouTube 一个视频的完整信息有 1 MB 左右，任务多了每次状态变化都要写一遍。
写文件在后台线程里做，界面不等它。
"""
import logging
import os
import math
import threading
import time
from dataclasses import asdict, fields

from . import config, core, logsafe
from .config import DATA, SUB_LANG_MODES

PATH = os.path.join(DATA, 'tasks.json')
UNFINISHED = (core.QUEUED, core.RUNNING, core.MERGING, core.PAUSED, core.FAILED)

# 续传要用的身份、命名、媒体格式、分片和附件。其他站点私有字段不落盘。
_MEDIA = set("""
    url url_candidates ext protocol manifest_url manifest_stream_number fragment_base_url fragments path duration
    fragment_count fragment_index filesize filesize_approx http_headers format format_id format_note
    language language_preference quality preference source_preference abr vbr tbr asr fps audio_channels
    width height resolution vcodec acodec dynamic_range aspect_ratio container has_drm is_from_start
    downloader_options hls_media_playlist_data extra_param_to_segment_url extra_param_to_key_url
    is_dash_periods needs_testing name data h264 alt_urls live vd_kind vd_source_id
""".split())
_INFO = _MEDIA | set(core._IDENTITY_KEYS) | set("""
    _type ie_key thumbnail thumbnails subtitles automatic_captions vd_gallery vd_gif vd_no_login
    is_live was_live live_status timestamp release_timestamp upload_date description tags
    channel_url uploader_url view_count like_count playlist playlist_id playlist_index playlist_title
    season_number episode_number track artist album chapter_number section_start section_end
""".split())
_HEADERS = {'user-agent', 'referer', 'origin', 'accept', 'accept-language', 'accept-encoding', 'range', 'connection'}


def _clean(value, allowed=_MEDIA):
    if isinstance(value, (list, tuple)):
        return [_clean(item) for item in value]
    if not isinstance(value, dict):
        return value
    out = {}
    for key, item in value.items():
        if key not in allowed:
            continue
        if key == 'http_headers':
            if isinstance(item, dict):
                out[key] = {k: v for k, v in item.items() if k.lower() in _HEADERS and isinstance(v, str)}
        elif key in ('subtitles', 'automatic_captions'):
            out[key] = {lang: _clean(tracks) for lang, tracks in (item or {}).items() if isinstance(tracks, list)}
        elif key == 'downloader_options':
            out[key] = _clean(item, {'http_chunk_size', 'ffmpeg_args', 'hls_use_mpegts'})
        else:
            out[key] = _clean(item)
    return out


def slim_info(info, option):
    """这个任务续传需要的视频信息（不含 Cookie）。"""
    out = _clean({k: v for k, v in info.items() if k != 'automatic_captions'}, _INFO)
    ids = {fid for fid, _ in option.streams or []}
    formats = info.get('formats') or []
    keep = [f for f in formats if f.get('format_id') in ids] or formats
    if formats:
        out['formats'] = [_clean(f) for f in keep]
    auto = info.get('automatic_captions')
    if auto:
        want = set()
        for mode in SUB_LANG_MODES:
            want.update(core.pick_subtitles(info, mode)[1])
        out['automatic_captions'] = {k: _clean(v) for k, v in auto.items() if k in want}
    return out


def _snapshot(tasks):
    items = []
    for t in tasks:
        if t.status not in UNFINISHED or t.live:        # 直播不能接着录：录到的部分已经是能放的文件了
            continue
        v = t.video
        slim = getattr(t, '_slim_info', None)
        if slim is None or slim[0] is not v.info:       # 过期重新解析后 info 会换成新的
            slim = t._slim_info = (v.info, slim_info(v.info, t.option))
        if not t.recovery and t.status in (core.RUNNING, core.MERGING):
            t.files.collect()  # 退出时后台下载可能还没停
        failed = t.status == core.FAILED
        info = slim[1]
        refresh = t.refresh_source
        if failed and t.option.kind != 'gallery' and info.get('webpage_url') and not core._sniffed(info):
            # 网站的临时地址可能过期。重试才请求原页，直链仍可按原地址续传。
            if info['webpage_url'] != info.get('url') and not any(
                    f.get('url') == info['webpage_url'] for f in info.get('formats', ())):
                info = {k: info[k] for k in (*core._IDENTITY_KEYS, 'vd_source_id', 'ext', 'duration') if k in info}
                if info.get('extractor_key') == 'DouyinShare':
                    keys = ('format_id', 'width', 'height', 'vcodec', 'acodec', 'filesize')
                    info['formats'] = [{k: f[k] for k in keys if k in f} for f in slim[1].get('formats', [])]
                refresh = True
        items.append({
            'recovery': t.recovery,
            'failed': failed, 'refresh_source': refresh,
            'error': logsafe.redact(t.error)[:1000] if failed else '',
            'detail': logsafe.redact(t.error_raw)[:2000] if failed else '',
            'video': {'url': v.url, 'info': info, 'title': v.title, 'platform': v.platform,
                      'duration': v.duration, 'uploader': v.uploader, 'locked': v.locked},
            'option': asdict(t.option),
            'out_dir': t.out_dir, 'save_cover': t.save_cover, 'save_subs': t.save_subs,
            'save_danmaku': t.save_danmaku, 'overwrite': t.overwrite, 'section': t.section, 'precise': t.precise,
            'cloud': t.cloud, 'cloud_account': t.cloud_account if t.cloud else '',
            'expected_name': t._expected_name, 'files': t.files.dump(),
            'pick': list(t.pick) if t.pick else None,
            'progress': t.progress, 'downloaded': t.downloaded, 'total': t.total,
            'skipped': t._frag.dump(),              # 跳过了哪几片：下完以后要告诉用户缺了多少
        })
    return items


_file_lock = threading.Lock()
_latest = None              # 等着写的最新一份 (序号, 内容)；写的过程中又有新的，只写最后那份
_latest_lock = threading.Lock()
_writer = None
_seq = 0                    # 每份快照的序号（越新越大）
_written = 0                # 已经写进文件的那份的序号：更旧的快照不能再覆盖它


def _next_seq():
    global _seq
    with _latest_lock:
        _seq += 1
        return _seq


def _write(items, seq):
    global _written
    with _file_lock:
        if seq <= _written:
            return
        with _latest_lock:
            if _latest is not None and seq < _latest[0]:
                return
        config.check_writable(PATH)
        if items:
            config.write_json(PATH, items, default=str)
        else:
            try:
                os.remove(PATH)
            except FileNotFoundError:
                pass
        _written = seq


def _pending(tasks):
    global _latest
    seq = _next_seq()      # 收集内容也可能阻塞，必须在这之前排好顺序
    job = seq, _snapshot(tasks)
    with _latest_lock:
        if seq > _written and (_latest is None or seq > _latest[0]):
            _latest = job
    return job


def _persist(job):
    global _latest
    seq, items = job
    for attempt in range(3):
        try:
            _write(items, seq)
        except (OSError, TypeError, ValueError) as exc:
            logging.getLogger(__name__).warning('保存任务列表失败（%d/3）：%s', attempt + 1, exc)
            if attempt == 2:
                raise
            time.sleep(0.1 * (attempt + 1))
        else:
            with _latest_lock:
                if _latest is job:
                    _latest = None
            return


def _drain():
    global _writer
    last = None
    while True:
        with _latest_lock:
            job = _latest
            if job is None or job is last:    # 连续失败的最新版保留待存，不能无限重试
                _writer = None
                return
        try:
            _persist(job)
        except (OSError, TypeError, ValueError):
            last = job


def save(tasks):
    """立即保存（退出软件时用）。返回保存了几个任务。"""
    # 退出刚发出暂停时，分段下载还会换一次进度文件。等它交回最终清单，所有任务共用一个时限。
    deadline = time.monotonic() + 1
    for t in tasks:
        if t._stop == 'pause':
            t._settled.wait(max(0, deadline - time.monotonic()))
    job = _pending(tasks)
    _persist(job)
    return len(job[1])


def save_async(tasks):
    """在后台线程里保存（任务状态变化时用），界面线程只负责收集要写的内容。"""
    global _writer
    _pending(tasks)
    with _latest_lock:
        if _writer is None:
            _writer = threading.Thread(target=_drain, daemon=True, name='tasks-save')
            _writer.start()


def load():
    items = config.read_json(PATH, list)
    tasks = []
    broken = False

    def valid(value, kind):
        if kind is float:
            return type(value) in (int, float) and math.isfinite(value) and value >= 0
        if kind is int:
            return type(value) is int and 0 <= value < 2**63
        return type(value) is kind and (kind is not str or '\0' not in value)

    def get(obj, key, default):
        nonlocal broken
        v = obj.get(key, default)
        if valid(v, type(default)):
            return v
        broken = True
        return default

    for it in items:
        try:
            v, opt = it['video'], it['option']
            if not (isinstance(v, dict) and isinstance(opt, dict) and isinstance(v['info'], dict)
                    and all(valid(v[k], str) for k in ('url', 'title', 'platform', 'uploader'))
                    and valid(it['out_dir'], str) and it['out_dir']
                    and all(valid(opt[k], str) for k in ('label', 'format', 'kind', 'tag'))):
                raise ValueError
            info = v['info']
            if info.get('duration') is not None and not valid(info['duration'], float):
                broken = True
                info.pop('duration')
            if 'is_live' in info and type(info['is_live']) is not bool:
                broken = True
                info.pop('is_live')
            # 确保下次做快照时，单条坏任务不会使整批都存不下来。
            if not isinstance(info.get('formats', []), list) or not all(
                    isinstance(x, dict) and isinstance(x.get('format_id'), (str, int, type(None)))
                    for x in info.get('formats', [])):
                raise ValueError
            for media in (info, *info.get('formats', [])):
                if media.get('language') is not None and not valid(media['language'], str):
                    broken = True
                    media.pop('language')
                pref = media.get('language_preference')
                if pref is not None and (type(pref) not in (int, float) or not math.isfinite(pref)):
                    broken = True
                    media.pop('language_preference')
            for k in ('subtitles', 'automatic_captions'):
                if info.get(k) is not None and not isinstance(info[k], dict):
                    broken = True
                    info.pop(k)
            video = core.ParsedVideo(url=v['url'], info=info, title=v['title'], platform=v['platform'],
                                     duration=get(v, 'duration', 0.0), uploader=v['uploader'], options=[],
                                     locked=get(v, 'locked', ''))
            values = {}
            for f in fields(core.QualityOption):
                if f.name in opt:
                    if valid(opt[f.name], f.type):
                        values[f.name] = opt[f.name]
                    else:
                        broken = True
            option = core.QualityOption(**values)
            # 图片直链和转 MP3 的源可能没有格式编号，部分旧任务保存的是数字编号。
            if not all(isinstance(x, list) and len(x) == 2 and valid(x[1], float)
                       and (x[0] is None or valid(x[0], str) or valid(x[0], int)) for x in option.streams):
                raise ValueError
            option.streams = [tuple(stream) for stream in option.streams]
            video.options = [option]
            t = core.DownloadTask(video, option, it['out_dir'], save_cover=get(it, 'save_cover', False))
            for k in ('save_subs', 'save_danmaku', 'overwrite', 'precise', 'cloud', 'cloud_account',
                      'progress', 'downloaded', 'total'):
                setattr(t, k, get(it, k, getattr(t, k)))
            # 选区或选择的图片坏了，不能改成下载、上传全部。
            if it.get('section') is not None:
                if not isinstance(it['section'], list):
                    raise ValueError
                a, b = it['section']
                if not valid(a, float) or not valid(b, float) or b <= a:
                    raise ValueError
                t.section = (a, b)
            if it.get('pick') is not None:
                pick = it['pick']
                if not isinstance(pick, list) or not pick or not all(type(x) is int and x > 0 for x in pick):
                    raise ValueError
                t.pick = tuple(pick)
            t._expected_name = get(it, 'expected_name', '')
            t.files.restore(it.get('files'))
            t._frag.load(it.get('skipped'))
            # 在单条任务的保护范围里试做快照，避免加载成功后阻断整批保存。
            t._slim_info = (info, slim_info(info, option))
            t.refresh_source = get(it, 'refresh_source', False)
            t.save_cover = get(it, 'save_cover', False)
            t.status = core.PAUSED
            if get(it, 'failed', False):
                t.status = core.FAILED
                t.error = logsafe.redact(get(it, 'error', '')) or '上次未完成，请重试'
                t.error_raw = logsafe.redact(get(it, 'detail', ''))
            rec = it.get('recovery')
            if rec:
                if (not isinstance(rec, dict) or rec.get('step') not in ('fix', 'gif', 'extras', 'burn', 'embed', 'publish')
                        or rec.get('step') in ('burn', 'embed') and not {'subs', 'autos'} <= rec.keys()
                        or not all(isinstance(rec.get(k, []), list) and all(valid(lang, str) for lang in rec.get(k, []))
                                   for k in ('subs', 'autos'))
                        or not all(valid(rec.get(k), str) for k in ('source', 'path', 'burned', 'xml', 'note'))
                        or not valid(rec.get('original', rec['path']), str)
                        or os.path.dirname(rec.get('original', rec['path'])) != os.path.dirname(rec['path'])
                        or not isinstance(rec.get('attachments'), dict)
                        or not all(valid(k, str) and valid(v, str) for k, v in rec['attachments'].items())):
                    raise ValueError
                t.recovery = rec
                if rec['path'] in t.files.dump()['files']:
                    t.filepath = rec['path']
                else:
                    t.error = '原文件已变动或不在原处，请检查保存位置'
            tasks.append(t)
        except (KeyError, TypeError, AttributeError, ValueError, OverflowError, OSError):
            broken = True
    if broken:
        config.preserve_broken(PATH)
    return tasks
