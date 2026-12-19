"""重启后只根据本机已有解析记录重新找同一作品和档位，队列不保存播放地址。"""
import hashlib
import json
import os
import parse_results as results


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _signature(info, opt):
    fmts = {f.get('format_id'): f for f in info.get('formats', [])}
    keys = ('width', 'height', 'vcodec', 'acodec', 'ext', 'language', 'dynamic_range')
    if info.get('extractor_key') == 'DouyinShare':
        keys += ('filesize',)
    return _hash([results._choice(opt), opt.res, [[fmts.get(fid, {}).get(k) for k in keys] for fid, _ in opt.streams]])


def video_resume_token(key, choice):
    from app.history import video_key
    info, opts, idx = results.selection(key, choice)
    if not info or info.get('is_live') or opts[idx].kind == 'gallery':
        return ''
    row = bridge._history.video_source(key=video_key(info))
    if not row or not row[2]:
        return ''
    return json.dumps([1, row[0], _hash(row[1:]), _signature(info, opts[idx])])


def resource(info, fid):
    from app.history import video_key
    return (video_key(info), fid)


def _completed_stamp(path, info, f, fid, expected=None):
    """仅供相同工作区续用已完成的直链流。标记里不写标题、地址、作品编号。"""
    from app import fastdl
    owner = os.path.join(os.path.dirname(path), '.job-owner')
    for p in (owner, path):
        if not os.path.isfile(p) or os.path.islink(p):
            raise ValueError
    with open(owner, 'rb') as mark:
        folder = mark.read(64).hex()
    st = os.stat(path, follow_symlinks=False)
    identity = fastdl.part_identity(path)
    exact = f.get('filesize') if info.get('extractor_key') == 'DouyinShare' else None
    if not folder or not identity or expected and identity != expected or not st.st_size or exact and st.st_size != exact:
        raise ValueError
    return _hash([folder, resource(info, fid), identity, st.st_size, st.st_mtime_ns,
                  [f.get(k) for k in ('width', 'height', 'vcodec', 'acodec', 'ext', 'language')]])


def remember_completed(path, info, f, fid, expected=None):
    from app import fastdl
    try:
        proof = _completed_stamp(path, info, f, fid, expected)
        with open(path + '.vdready', 'x', encoding='ascii') as out:
            out.write(proof)
    except (ValueError, OSError) as e:
        raise fastdl.ChangedPart() from e


def completed(path, info, f, fid):
    marker = path + '.vdready'
    if not os.path.isfile(marker) or os.path.islink(marker):
        return False
    try:
        with open(marker, encoding='ascii') as src:
            return src.read(65) == _completed_stamp(path, info, f, fid)
    except (ValueError, OSError):
        return False


def _safe_part(path, exact, identity):
    from app import fastdl
    state = path + '.vdstate'
    if not all(os.path.isfile(p) and not os.path.islink(p) for p in (path, state)) or os.path.getsize(state) > 1024 * 1024:
        return False
    with open(state, encoding='utf-8') as file:
        s = json.load(file)
    if not isinstance(s, dict) or s.get('version') != 1 or s.get('resource') != _hash(identity):
        return False
    total = s.get('total')
    if (not total or s.get('file') != fastdl.part_identity(path) or not s.get('file')
            or total != os.path.getsize(path) or exact and total != exact):
        return False
    last = 0
    for a, b, done in sorted(s['segments']):
        if not all(type(v) is int for v in (a, b, done)) or not last <= a <= a + done <= b <= total:
            return False
        last = b
    return isinstance(s['segments'], list)


def _restart(info, opt, folder):
    """只认这个任务的直链进度文件，分片、孤件和别的内容原样保留。"""
    try:
        if os.path.islink(folder):
            return True
        names = set(os.listdir(folder)) - {'.job-owner'} if os.path.isdir(folder) else set()
        fmts = {f.get('format_id'): f for f in info.get('formats', [])}
        for fid, _ in opt.streams:
            f = fmts.get(fid, {})
            if not bridge._is_direct(f):
                continue
            target = bridge._fast_path(info, f, fid, folder)
            ready = os.path.basename(target)
            path = target + '.part'
            name = os.path.basename(path)
            if ready in names:
                if name in names or not completed(target, info, f, fid):
                    return True
                names.difference_update((ready, ready + '.vdready'))
            elif name + '.vdready' in names:
                if not completed(path, info, f, fid):
                    return True
                names.difference_update((name, name + '.vdready'))
            elif name in names:
                exact = f.get('filesize') if info.get('extractor_key') == 'DouyinShare' else None
                if not _safe_part(path, exact, resource(info, fid)):
                    return True
                names.difference_update((name, name + '.vdstate'))
        return bool(names)
    except (KeyError, ValueError, TypeError, OSError):
        return True


def video_resume(token, out_dir, callback):
    from app import fastdl
    from app.history import video_key
    core = bridge._core
    cancelled = json.dumps({'cancelled': True})
    gone = json.dumps({'error': '找不到对应的解析记录，请重新解析。原来的临时文件已保留。'}, ensure_ascii=False)
    if callback.is_cancelled():
        return cancelled
    try:
        version, row_id, source, signature = json.loads(token)
        if version != 1 or type(row_id) is not int:
            return gone
        row = bridge._history.video_source(row_id=row_id)
        if not row or not row[2] or _hash(row[1:]) != source:
            return gone
    except (ValueError, TypeError, OverflowError):
        return gone
    try:
        opts = dict(core.base_options(bridge._settings(), core._Logger()), writesubtitles=True, extract_flat='in_playlist')
        raw = fastdl.cancellable(lambda: core.extract(opts, row[2], again=lambda _: not callback.is_cancelled()), callback.is_cancelled)
        info = core.yt().YoutubeDL.sanitize_info(raw, True)
        if info.get('_type') == 'playlist' or info.get('is_live') or video_key(info) != row[1]:
            return gone
        info, options = bridge._phone_options(info)
        opt = next((o for o in options if _signature(info, o) == signature), None)
        if callback.is_cancelled():
            return cancelled
        if not opt:
            return json.dumps({'error': '这次没拿到原来的画质或格式。已保留进度，请稍后重试。'}, ensure_ascii=False)
        restart = _restart(info, opt, out_dir)
        info['_vd_restored'] = True
        key = results.remember((info, options))
        return json.dumps(dict(key=key, choice=results._choice(opt), restart=restart))
    except fastdl.Cancelled:
        return cancelled
    except Exception:  # noqa: BLE001 - 不把含临时地址的异常写进队列
        return cancelled if callback.is_cancelled() else json.dumps(
            {'error': '暂时没能重新解析，请检查网络和登录状态后重试。进度已保留。'}, ensure_ascii=False)


import android_bridge as bridge  # noqa: E402
