"""解析、列表与卡片结果。"""
import json
import re
import time
import parse_results as results
from parse_results import _choice


def _col_summary(col):
    if not col:
        return None
    entries = col.get('entries')
    from app import collection
    return {'kind': col['kind'], 'title': col.get('title') or '', 'current': col.get('current', -1),
            'count': len(entries) if entries is not None else -1,
            'pos': collection.position(col)}


def needs_queue(url):
    return bool(bridge._core.needs_queue(url))


@results.publishing
def parse(url, probe=True, note=None, playlet=''):
    """解析链接，返回 JSON 字符串。note：Kotlin 的 ParseNote，要多等一会儿时在卡片上说一声；它返回 False 表示卡片已经移除了。

    单个视频：{key, title, platform, uploader, duration, thumbnail, options, subs, history, collection?}
    一个链接里有好几个视频（一条推文里的几个视频 / 动图等）：{videos: [单个视频, …]}，和电脑版一样一个视频一张卡片
    播放列表/收藏夹等：{playlist: {kind, title, entries}}（和 videos 可能同时有）
    出错：{error: 出了什么事, body: 怎么办, act: 卡片上给哪个按钮（见 explain.py）, site, dead}
    """
    from app import explain
    core = bridge._core
    bili = _bili_list_result(url)
    if bili is not None:
        return json.dumps(bili, ensure_ascii=False)
    s = bridge._settings()
    logger = core._Logger()
    opts = core.base_options(s, logger)
    opts['extract_flat'] = 'in_playlist'
    opts['writesubtitles'] = True              # 只取字幕列表，不下载
    again = None if note is None else lambda text: bool(note.show(text))
    try:
        try:
            raw_info = core.extract(opts, url, log=bridge._print, again=again)
        except Exception as e:  # noqa: BLE001
            if not core.worth_retry(*bridge._plain_error(e, url)):
                raise
            print(f'解析时网络出错，再试一次：{str(e)[:160]}')         # 偶发的超时、断连：和电脑版一样自动再试一次
            time.sleep(1.5)
            raw_info = core.extract(opts, url, log=bridge._print, again=again)
    except Exception as e:  # noqa: BLE001
        msg, raw = bridge._plain_error(e, url)
        why, raw_info = explain.explain(url, core.parse_message(msg, raw), raw, s, bridge._login_saved, bridge._print), None
        if why.act == explain.SNIFF:
            # 没有专门解析器的网站、不让软件直接读的网站：从网页里找视频地址（网页嗅探），找到了就当成这个链接的解析结果
            from app import page_sniff
            try:
                raw_info, drm, title = _sniff_page(url, opts, note) if url.startswith(('http://', 'https://')) else (None, False, '')
            except page_sniff.AudioOnly:
                why = explain.Why(page_sniff.AUDIO_NOTE)
            except InterruptedError:
                return json.dumps({'error': '已停止'}, ensure_ascii=False)
            else:
                if raw_info is None:
                    why = (explain.nothing_found(url, s, bridge._login_saved, bridge._print, drm=drm, title=title) if msg.startswith('暂不支持') or title else
                           explain.explain(url, core.parse_message(msg, raw), raw, s, bridge._login_saved, bridge._print, looked=True))
        if raw_info is None:
            return json.dumps(_failed(why, raw, logger), ensure_ascii=False)
    if raw_info.get('_type') == 'playlist':
        # 注意：sanitize_info(…, True) 会删掉 entries，所以播放列表要在清理前处理
        res = _playlist_result(raw_info, url, s, logger)
    else:
        info = core.yt().YoutubeDL.sanitize_info(raw_info, True)
        if playlet:
            from app import collection
            if not collection.apply_playlet(info, json.loads(playlet)):
                return json.dumps({'error': '作品编号和所选短剧不符，请重新打开短剧选集'}, ensure_ascii=False)
        res = bridge._video_result(info, url, s, logger, probe)
    if 'error' in res:
        res = _failed(explain.explain(url, res['error'], '', s, bridge._login_saved, bridge._print), '', logger)
    return json.dumps(res, ensure_ascii=False)


def _failed(why, raw, logger):
    """没解析成功。outdated：报错像是解析内核过期了（界面据此马上查一次新内核）；
    latest_error：查到已经是最新内核时换上的话（不再叫人去更新内核）；log：写进日志，出问题时好查"""
    core = bridge._core
    return {'error': why.head, 'body': why.body, 'act': why.act, 'site': why.site, 'dead': why.dead, 'help': why.help, 'raw': raw[:500],
            'outdated': core.looks_outdated(raw) and not why.dead, 'log': '\n'.join(w[:300] for w in logger.warnings),
            'latest_error': core.OUTDATED_LATEST_TEXT if why.head == core.OUTDATED_TEXT else ''}


def _bili_error(e):
    """bili_lists 的报错是按电脑版写的（「左下角头像菜单里扫码登录」）：换成手机版的入口"""
    return str(e).replace('左下角头像菜单里', '在「设置」页顶部')


def _bili_list_result(url):
    """B站 UP 主主页 / 收藏夹 / 合集 / 系列 / 稍后再看（同电脑版 core.Parser._bili_list）：自己读列表，
    返回 {playlist: …}（带 sources / source / key，选集面板里可以切换来源）或 {error}；不是这类链接返回 None"""
    if 'bilibili.com' not in url and 'b23.tv' not in url and 'bili2233.cn' not in url:
        return None
    from app import bili_lists
    proxy = bridge._settings().proxy
    m = bili_lists.match(url)
    if m is None and bili_lists.is_short(url):
        try:
            m = bili_lists.match(bili_lists.resolve_short(url, proxy))
        except Exception:  # noqa: BLE001 - 短链跳转失败：交给 yt-dlp 照常解析
            m = None
    if m is None:
        return None
    try:
        col = bili_lists.collection(m, proxy)
    except Exception as e:  # noqa: BLE001
        return {'error': f'读取 B站 列表失败：{_bili_error(e)}'}
    if not col.get('entries') and len(col.get('sources') or []) <= 1:
        return {'error': '这个列表是空的（或者全是音频 / 课程，不是视频）'}
    _list_record(col, url)
    return {'playlist': _list_sheet(col)}


def _list_record(col, url):
    """列表（B站 主页 / 收藏夹 / 播放列表）也记一条解析记录（同电脑版）：历史记录里点一下就能重新打开"""
    from app import collection
    info = ' · '.join(x for x in (collection.kind_label(col), collection.summary(col)) if x)
    try:
        bridge._history.add_parse('video', col.get('pkey') or f'list:{url}', col.get('title') or url, col.get('platform') or '',
                           col.get('uploader') or '', url, info, len(col.get('entries') or []))
    except Exception:  # noqa: BLE001 - 记不上历史不影响解析
        pass


def _list_sheet(col):
    """B站 列表 → 选集面板的内容；列表本身留在 _cols 里（切换来源时用）"""
    key = results.remember(col=col)
    from app import collection
    return {'key': key, 'kind': col['kind'], 'title': col.get('title') or '', 'current': -1,
            'posts': col.get('posts'),
            'platform': col.get('platform') or '', 'uploader': col.get('uploader') or '',
            'label': collection.kind_label(col), 'summary': collection.summary(col),
            'entries': col.get('entries') or [], 'source': col.get('source') or '',
            'sources': [{'key': x['key'], 'label': x.get('label') or x.get('title') or '', 'count': x.get('count') or 0}
                        for x in col.get('sources') or []]}


def collection_switch(key, source):
    """选集面板里换了来源（投稿 / 某个收藏夹 / 合集…）：返回 {entries, source} 或 {error}"""
    col = results.collection(key)
    if not col:
        return json.dumps({'error': '列表已过期，请重新解析'}, ensure_ascii=False)
    from app import bili_lists
    try:
        entries = bili_lists.switch(dict(col, sources=[dict(src) for src in col['sources']]), source,
                                     bridge._settings().proxy)
    except Exception as e:  # noqa: BLE001
        return json.dumps({'error': _bili_error(e)}, ensure_ascii=False)
    return json.dumps({'entries': entries, 'source': source}, ensure_ascii=False)


def collection_more(key, source, cursor, urls):
    """只返回增量。切换或停止前的请求即使晚到，也不能改写选集或推进页码。"""
    from app import bili_lists
    col = results.collection(key) or {}
    src = next((s for s in col.get('sources', []) if s['key'] == source and s.get('kind') == '投稿视频'), None)
    if not src:
        return json.dumps({'error': '列表已过期，请重新解析'}, ensure_ascii=False)
    try:
        entries, state = bili_lists.post_page(src, json.loads(cursor), set(urls.splitlines()), proxy=bridge._settings().proxy)
    except Exception as e:  # noqa: BLE001
        return json.dumps({'error': _bili_error(e)}, ensure_ascii=False)
    return json.dumps({'entries': entries, 'posts': state}, ensure_ascii=False)


@results.publishing
def bili_favorites():
    """「我的 B站 收藏夹」：自己的全部收藏夹（含私密）、收藏的合集、稍后再看。返回 {playlist} 或 {error}"""
    from app import bili_lists
    try:
        col = bili_lists.my_collection(bridge._settings().proxy)
    except Exception as e:  # noqa: BLE001
        return json.dumps({'error': _bili_error(e)}, ensure_ascii=False)
    return json.dumps({'playlist': _list_sheet(col)}, ensure_ascii=False)


def _is_full_video(e):
    """播放列表里的这一项已经是完整的视频（带着格式，或者本身就是视频文件地址）：直接当成解析结果，不用再解析一次。
    和电脑版 core.Parser 的判断一样：一条推文里的多个视频 / 动图、抖音图集等是这样；YouTube 播放列表、频道里只有地址"""
    return bool(e.get('formats') or (e.get('url') and e.get('_type', 'video') == 'video'))


def _playlist_result(raw_info, url, s, logger):
    """yt-dlp 给的是一组视频时：完整的视频直接变成解析结果 {videos: […]}（以前这种会弹出一个点了也解析不出来的选集），
    只有地址的那些才弹选集 {playlist: …}"""
    from app import collection
    entries = [e for e in (raw_info.get('entries') or []) if e]
    full = [e for e in entries if _is_full_video(e)]
    refs = [e for e in entries if not _is_full_video(e)]
    videos, first_error = [], None
    for e in full:
        r = bridge._video_result(bridge._core.yt().YoutubeDL.sanitize_info(e, True), url, s, logger, probe=False)
        if 'error' in r:
            first_error = first_error or r
        else:
            videos.append(r)
    col = collection.from_playlist(dict(raw_info, entries=refs)) if refs else None
    if col:
        col['platform'] = bridge._core.platform_name(raw_info)
        _list_record(col, url)
        col['label'], col['summary'] = collection.kind_label(col), collection.summary(col)
    out = {}
    if videos:
        out['videos'] = videos
    if col:
        out['playlist'] = col
    return out or first_error or {'error': '播放列表是空的'}


def _video_result(info, url, s, logger, probe=True):
    """一个视频（已经 sanitize 过的 info）→ 交给界面的解析结果（dict），并记一条解析记录"""
    core = bridge._core
    if info.get('is_live'):         # 手机上的 FFmpeg 不联网、只会换封装：直播录不了
        return {'error': '正在直播的在手机上录不了：等直播结束、有了回放再下载，或者用电脑版录（边播边录，存成 MP4）'}
    info, options = bridge._phone_options(info)
    if not bridge._show_hdr and not any(o.kind == 'video' for o in options) and core.hdr_only(info):
        return {'error': '这个视频只有 HDR / 杜比视界版本：在「下载选项」里打开「显示 HDR / 杜比视界版本」后可以下载'}
    if not options:
        return {'error': '这个视频的格式手机版暂时处理不了'}
    from app.history import video_key
    from app.core import direct_media
    col = None
    if probe:
        from app import collection
        col = collection.probe(info, url, lambda u: core.Parser._flat(u, s))
    key = results.remember((info, options), col)
    human, autos = core.pick_subtitles(info, 'zh_orig')
    subs = [core.sub_name(x) for x in human] + [core.sub_name(x, True) for x in autos]
    hist = []
    try:
        hist = [{'quality': h['quality'], 'uri': h['filepath'], 'ts': h['ts']} for h in bridge._history.lookup(info)]
    except Exception:  # noqa: BLE001
        pass
    try:
        dur = int(round(info.get('duration') or 0))
        length = (f'{dur // 3600}:{dur // 60 % 60:02d}:{dur % 60:02d}' if dur >= 3600 else f'{dur // 60:02d}:{dur % 60:02d}') \
            if dur else ''
        bridge._history.add_parse('video', video_key(info), info.get('title') or url, core.platform_name(info),
                           info.get('uploader') or info.get('channel') or '', info.get('webpage_url') or url,
                           core.short_summary(info, options, length))
    except Exception:  # noqa: BLE001 - 记不上历史不影响解析
        pass
    return {
        'key': key, 'video_key': video_key(info),
        'url': info.get('webpage_url') or url,
        'title': info.get('title') or info.get('id') or url,
        'platform': core.platform_name(info),
        'uploader': info.get('uploader') or info.get('channel') or '',
        'duration': info.get('duration') or 0,
        'thumbnail': _cover_url(info),
        'locked': logger.locked_formats,
        'subs': subs,
        'danmaku': core.has_danmaku(info),
        'comment_count': info.get('comment_count') or 0,
        'history': hist,
        'collection': _col_summary(col),
        'gallery': core.gallery_summary(info) if core.is_gallery(info) else '',      # 图文帖：「17 张图片」
        # 图文帖的每张图：[第几张, 小图地址, 有没有实况, 原图地址]（卡片上的小缩略图、选图片的网格）
        'images': [[it['i'], it['thumb'], it['live'], it['url']] for it in core.gallery_items(info)]
        if core.is_gallery(info) else [],
        'options': [{'choice': _choice(o), 'label': o.label, 'tag': o.tag, 'kind': o.kind, 'size': o.size, 'res': o.res,
                     'preview': o.preview,
                     'streams': len(o.streams), 'direct': direct_media.candidate(info, o), 'save': bridge._GALLERY_SAVE.get(o.format, '')} for o in options],
    }


def _sniff_page(url, opts, note=None):
    """网页嗅探：先读网页源码，几秒就好；没有的话在后台打开网页播放一下，看播放器去请求哪些地址（见 page_sniff）。
    找到视频地址后带着这个网页的 Referer 再解析一次。
    返回 (解析结果, 是不是加了密的, 网页的标题)；找不到时解析结果是 None，网页打不开时标题是空的。"""
    from app import page_sniff
    title, locked, audio = '', False, False

    def stopped():
        return note is not None and not note.show('正在从网页里找视频…')

    def dynamic():
        if not bridge._page_watch:
            return '', [], False
        if note is None:
            return page_sniff.from_browser(bridge._page_watch(url), url, bridge._print)
        data = bridge._page_watch(url, note)
        return page_sniff.from_browser(data, url, bridge._print, stopped=stopped)

    for look in (lambda: (*page_sniff.sniff_static(url, log=bridge._print, stopped=stopped), False), dynamic):
        if stopped():
            raise InterruptedError
        try:
            name, found, drm = look()
        except Exception as e:  # noqa: BLE001 - 网页打不开、不让读
            print(f'网页嗅探：{type(e).__name__}')
            continue
        if stopped():
            raise InterruptedError
        info = bridge._first_video(found, name or title, opts)
        if info is not None:
            return info, False, name
        title = name or title
        locked = locked or drm or any(r.protected for r in found)
        audio = audio or page_sniff.audio_only(found)
    if audio and not locked:
        raise page_sniff.AudioOnly(page_sniff.AUDIO_NOTE)
    return None, locked, title


def _first_video(found, title, opts):
    """网页里找到的几个地址，第一个真的能解析的。同一个视频有好几个版本时，优先 H.264（手机合并、播放都更稳），其次有清晰度信息的"""
    from app import page_sniff, sniffer
    cands = [r for r in page_sniff.ordered(found) if not r.protected and not r.small]
    cands.sort(key=lambda r: r.codec == 'H.265')
    core = bridge._core
    # 同一路径仅画质不同的单文件可组成一张卡片。仍最多解析三个候选，不混入另一段视频。
    first = source = None
    for res in cands[:3]:
        if first and (res.kind != 'file' or not res.heights or sniffer.media_group(res.url) != source):
            continue
        o = dict(opts, http_headers=dict(res.headers))
        o.pop('extract_flat', None)
        try:
            with core.new_ydl(o) as ydl:
                info = core.tidy_live(core.name_hls_audio(ydl, ydl.sanitize_info(ydl.extract_info(res.url, download=False))), ydl)
        except Exception:  # noqa: BLE001
            continue
        if info.get('_type') == 'playlist':
            continue
        info = dict(info, title=title or res.host, id=res.stable_id(), webpage_url=res.page_url,
                    extractor_key='Generic')
        core._apply_sniff_hint(info, {'codec': res.codec, 'height': res.heights[0] if len(res.heights) == 1 else 0})
        formats = info.get('formats') or []
        if formats and all(f.get('vcodec') == 'none' for f in formats):
            res.mime = 'audio/unknown'
            continue
        if res.kind != 'file' or not res.heights or len(formats) != 1 or formats[0].get('fragments'):
            if not first:
                return info
            continue
        height = res.heights[0]
        if not first:
            first, source = info, sniffer.media_group(res.url)
        elif not any(f.get('height') == height for f in first['formats']):
            first['formats'].append(dict(formats[0], format_id=f'sniff-{height}'))
    return first


def collection_entries(key):
    """选集窗口用：返回 {kind, title, current, entries:[{url,title,duration}]}（频道视频这类会在这时才去获取）。"""
    col = results.collection(key)
    if not col:
        return json.dumps({'error': '没有找到这个合集'}, ensure_ascii=False)
    if col.get('entries') is None:
        from app import collection
        try:
            collection.load_lazy(col, lambda u: bridge._core.Parser._flat(u, bridge._settings()))
        except Exception as e:  # noqa: BLE001
            return json.dumps({'error': bridge._core.friendly_error(e)[0]}, ensure_ascii=False)
    return json.dumps({'kind': col['kind'], 'title': col.get('title') or '', 'current': col.get('current', -1),
                       'entries': col['entries'], 'episodes': col.get('episodes') or 0}, ensure_ascii=False)


def _cover_url(info):
    url = info.get('thumbnail') or ''
    if not url:
        thumbs = [t for t in info.get('thumbnails') or [] if t.get('url')]
        url = thumbs[-1]['url'] if thumbs else ''
    if url.startswith('//'):
        url = 'https:' + url
    elif url.startswith('http://'):
        url = 'https://' + url[7:]
    return url


# 磁力链接交给网盘引擎（BT 种子）。它里面常带着没编码的 Tracker / 网页源地址（&tr=http://…），找视频链接前先去掉
_MAGNET_RE = re.compile(r'magnet:\?[^\s"\'<>，。；！？、（）【】《》「」]+', re.I)


def extract_urls(text):
    return json.dumps(bridge._core.extract_urls(_MAGNET_RE.sub(' ', text or '')))


def unwrap_links(text):
    """迅雷链接、只有特征码的磁力先还原成普通链接（见 core.unwrap_links）"""
    return bridge._core.unwrap_links(text)


def no_link_reason(text):
    return bridge._core.no_link_reason(text)


# 定义完成后再取共享入口，单独导入本模块也不会拿到一半的定义。
import android_bridge as bridge  # noqa: E402
