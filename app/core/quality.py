"""清晰度选项"""
from dataclasses import dataclass, field


@dataclass
class QualityOption:
    label: str             # 下拉框显示
    tag: str               # 写入文件名，如 1080p60
    format: str            # yt-dlp 格式选择器
    kind: str              # video / audio / image
    res: int = 0           # 短边像素，用于排序和「全部设为」
    size: int = 0          # 预估字节数
    streams: list = field(default_factory=list)   # [(format_id, 预估大小)]
    convert: str = ''      # 下载后转换成：mp3 / flac / m4a（音频）、gif（X 的动图）
    limit: int = 0         # 存成 GIF 时压到多少字节以内，0 = 不压
    variant: str = ''      # 网站明确标注的 source / preview，不改真实分辨率和格式编号

    @property
    def preview(self):
        return self.variant == 'preview'

    @property
    def video_order(self):
        return _video_order(self.res, self.variant)

    @property
    def selection(self):
        # 同一个下载源可以保存成视频、原音轨和 MP3，重画卡片时也要区分。
        return (self.format, self.kind, self.convert, self.limit) if self.convert else self.format


def _video_order(res, variant):
    # Iwara 无尺寸的原画在数字档前，预览在所有正片后。已知尺寸按像素排，同档原画优先。
    return (-1 if variant == 'preview' else int(variant == 'source' and not res), res, variant == 'source')


_STD_RES = (144, 240, 360, 480, 540, 576, 720, 1080, 1440, 2160, 4320)
_CODEC_FAMILY = (('avc', 'h264'), ('h264', 'h264'), ('hvc', 'h265'), ('hev', 'h265'), ('h265', 'h265'),
                 ('vp09', 'vp9'), ('vp9', 'vp9'), ('vp8', 'vp8'), ('av01', 'av1'), ('av1', 'av1'))
_CODEC_LABEL = {'h264': 'H.264', 'h265': 'H.265', 'vp9': 'VP9', 'vp8': 'VP8', 'av1': 'AV1'}
_CODEC_RANK = {
    'compat': {'h264': 0, None: 0, 'vp9': 1, 'vp8': 2, 'h265': 2, 'av1': 3},
    'quality': {'av1': 0, 'vp9': 1, 'h265': 1, 'h264': 2, None: 2, 'vp8': 3},
}
# 指定编码：这个清晰度有这种编码就选它，没有的按兼容优先的顺序选
_CODEC_RANK.update({fam: {**_CODEC_RANK['compat'], fam: -1} for fam in ('h264', 'h265', 'av1', 'vp9')})
CODEC_PREFS = ('best', *_CODEC_RANK)      # best 画质优先：不看编码，同一清晰度选码率最高的


def codec_family(vcodec):
    v = (vcodec or '').lower()
    for prefix, fam in _CODEC_FAMILY:
        if v.startswith(prefix):
            return fam
    return None


_HINT_VCODEC = {'H.265': 'hvc1', 'H.264': 'avc1', 'AV1': 'av01', 'VP9': 'vp09'}


def _apply_sniff_hint(info, extra):
    """网页嗅探时从播放列表 / 初始化段读到的编码和分辨率：yt-dlp 自己看不出来时（只有一个没写分辨率的格式）补上。"""
    formats = info.get('formats') or []
    if len(formats) != 1:
        return
    f = formats[0]
    if extra.get('height') and not (f.get('height') or f.get('width')):
        f['height'] = int(extra['height'])
    codec = _HINT_VCODEC.get(extra.get('codec') or '')
    if codec and f.get('vcodec') in (None, '', 'unknown'):
        f['vcodec'] = codec


def short_side(f):
    w, h = f.get('width'), f.get('height')
    s = min(w, h) if w and h else (h or w or 0)
    for std in _STD_RES:
        if abs(s - std) <= std * 0.015:
            return std
    return s


def fmt_size(n):
    if not n:
        return '未知'
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return f'{n:.0f} {unit}' if unit in ('B', 'KB') else f'{n:.1f} {unit}'
        n /= 1024


def _size(f, duration=None):
    s = f.get('filesize') or f.get('filesize_approx')
    if not s and f.get('tbr') and duration:
        s = f['tbr'] * 1000 / 8 * duration
    if not s and duration and _is_audio(f) and not _special_audio(f):
        # HLS 里单独放的声音不写码率：按最常见的 128 kbps 估。不估的话选项里只算了画面（TED 标 30 MB，存下来 43 MB）
        s = 16000 * duration
    return int(s or 0)


def _is_video(f):
    if f.get('format_note') == 'storyboard' or f.get('ext') == 'mhtml' or f.get('protocol') == 'mhtml':
        return False
    vc = f.get('vcodec')
    if vc == 'none':
        return False
    return vc is not None or bool(f.get('height') or f.get('width')) or f.get('ext') in ('mp4', 'webm', 'flv', 'mkv', 'mov')


def _has_audio(f):
    return f.get('acodec') != 'none'


def _is_audio(f):
    """单独的一条声音。HLS 把声音单独放时（EXT-X-MEDIA:TYPE=AUDIO），播放列表里常常不写编码，yt-dlp 给的 acodec 是空的：
    也要算，不然视频和声音分开的网站下下来没有声音"""
    return f.get('vcodec') == 'none' and f.get('acodec') != 'none' and f.get('ext') not in ('mhtml', 'jpg', 'jpeg', 'png', 'webp')


def _special_audio(f):
    return (f.get('acodec') or '').lower().startswith(('flac', 'alac', 'ec-3', 'ac-3', 'eac3'))


def _audio_name(f, info=None):
    """音轨的编码名：AAC / Opus / FLAC 无损 / 杜比全景声 …"""
    a = (f.get('acodec') or '').lower()
    if a.startswith('flac'):
        return 'FLAC 无损'
    if a.startswith('alac'):
        return 'ALAC 无损'
    if a.startswith(('ec-3', 'eac3')):
        # B站的杜比音轨是杜比全景声（Dolby Atmos，E-AC-3 JOC）
        bili = ((info or {}).get('extractor_key') or '').startswith('BiliBili')
        return '杜比全景声' if bili or 'atmos' in (f.get('format_note') or '').lower() else '杜比数字+'
    if a.startswith('ac-3'):
        return '杜比数字'
    for prefix, name in (('mp4a', 'AAC'), ('aac', 'AAC'), ('opus', 'Opus'), ('vorbis', 'Vorbis'), ('mp3', 'MP3')):
        if a.startswith(prefix):
            return name
    return (f.get('ext') or '音频').upper() if a else '原始音轨'


def _rate(f):
    """码率 kbps（总码率，没有就用视频 / 音频码率）"""
    return f.get('tbr') or f.get('vbr') or f.get('abr') or 0


def fmt_rate(kbps):
    if not kbps:
        return ''
    return f'{kbps / 1000:.1f} Mbps' if kbps >= 1000 else f'{kbps:.0f} kbps'


def _proto_rank(f):
    p = f.get('protocol') or ''
    if p in ('https', 'http'):
        return 0
    if 'dash' in p:
        return 1
    if 'm3u8' in p:
        return 2
    return 3


def _fair_rate(f, duration=None):
    """同一清晰度的几种格式比码率用：列表里没写码率的按文件大小算；HLS / DASH 写的码率带着余量（HLS 的还含音频），
    同一个版本会比直链的高一点，打九折再比。不知道时是 0。"""
    rate = f.get('tbr') or f.get('vbr') or 0
    if not rate and duration and f.get('filesize'):
        rate = f['filesize'] * 8 / duration / 1000
    return rate * (0.9 if _proto_rank(f) else 1)


def pick_format(formats, codec_pref, duration=None):
    """同一个清晰度有几种格式时选哪个"""
    if codec_pref == 'best' and all(_fair_rate(f, duration) for f in formats):
        # 画质优先只看码率：不看编码，也不看协议（YouTube 的「高码率版」只有 HLS，先看协议会被普通版盖掉）
        return max(formats, key=lambda f: (_fair_rate(f, duration), -_proto_rank(f)))
    rank = {} if codec_pref == 'best' else _CODEC_RANK.get(codec_pref, _CODEC_RANK['compat'])
    return min(formats, key=lambda f: (rank.get(codec_family(f.get('vcodec')), 3), _proto_rank(f),
                                       -(f.get('tbr') or 0), -_size(f, duration)))


HDR_ONLY_MSG = '这个视频只有 HDR / 杜比视界版本：打开输入框下方的「HDR」开关（或 设置 → 下载 里的「显示 HDR / 杜比视界版本」）后可以下载'


def hdr_only(info):
    """视频只有 HDR 版本（没有普通 SDR 画面）"""
    vids = [f for f in info.get('formats') or [] if _is_video(f)]
    return bool(vids) and all((f.get('dynamic_range') or 'SDR').upper() != 'SDR' for f in vids)


def _res_name(res):
    return '8K' if res >= 4320 else '4K' if res >= 2160 else '2K' if res >= 1440 else f'{res}P'


GALLERY_TAG = '图文'


def is_gallery(info):
    """图文帖（见 extractors.gallery_info）"""
    return bool((info or {}).get('vd_gallery'))


def gallery_summary(info):
    """卡片 / 解析记录上的一句话：「17 张图片」「4 张图片 · 2 段实况」"""
    imgs = (info or {}).get('vd_gallery') or []
    lives = sum(1 for i in imgs if i.get('live'))
    return f'{len(imgs)} 张图片' + (f' · {lives} 段实况' if lives else '')


def short_summary(info, options, length=''):
    """卡片 / 解析记录上的一句话：「12:34 · 最高 1080P」「17 张图片」「GIF 动图」。length：时长文字"""
    if is_gallery(info):
        return gallery_summary(info)
    if (info or {}).get('vd_gif'):
        return 'GIF 动图'
    best = next((o.tag for o in options if o.kind == 'video'), '')
    if (info or {}).get('is_live'):
        length = '正在直播'
    return ' · '.join(x for x in (length, f'最高 {best}' if best else '') if x)


def gallery_options(info, codec_pref='compat', merge_audio=None, hdr=True):
    """图文帖的选项：有实况图时「图片 + 实况视频」排第一（帖子里的东西全要），再是「只要图片」；
    背景音乐是普通的音频格式，照常列在后面。"""
    imgs = info.get('vd_gallery') or []
    n = len(imgs)
    exts = [(i.get('ext') or 'jpg').upper() for i in imgs]
    ext = max(set(exts), key=exts.count) if exts else 'JPG'
    big = max(imgs, key=lambda i: (i.get('width') or 0) * (i.get('height') or 0)) if imgs else {}
    dim = f'{big["width"]}×{big["height"]}' if big.get('width') and big.get('height') else ''
    lives = sum(1 for i in imgs if i.get('live'))
    pics = f'全部 {n} 张图片' if n > 1 else '图片'
    opts = []
    if lives:
        opts.append(QualityOption(label=' · '.join(x for x in (f'{pics} + {lives} 段实况视频', ext) if x),
                                  tag=GALLERY_TAG, format='gallery+live', kind='gallery', streams=[('gallery', 0)]))
    opts.append(QualityOption(label=' · '.join(x for x in (pics + ('（不要实况视频）' if lives else ''), ext,
                                                          (f'最大 {dim}' if n > 1 else dim) if dim else '') if x),
                              tag=GALLERY_TAG, format='gallery', kind='gallery', streams=[('gallery', 0)]))
    rest = [f for f in info.get('formats') or [] if f.get('format_id') != 'gallery']
    if rest:
        more = build_options({**info, 'formats': rest, 'vd_gallery': None}, codec_pref, merge_audio, hdr)
        opts += [o for o in more if o.kind == 'audio']
    return opts


GIF_LIMIT = 1_000_000      # QQ、微信里太大的 GIF 别人看到的只是静图：默认压到 1 MB 以内


def gif_options(info):
    """X 的动图：X 在上传时就把 GIF 转成了 MP4（原来的 GIF 没有留），下载后再转回 GIF，想要 MP4 的也能直接存"""
    f = (info.get('formats') or [info])[0]
    fid, size, res = f.get('format_id') or 'best', _size(f, info.get('duration')), short_side(f)
    dim = f'{f["width"]}×{f["height"]}' if f.get('width') and f.get('height') else ''
    streams = [(fid, size)]
    return [
        QualityOption(label='GIF 动图 · 压到 1 MB 以内（QQ、微信里能动）', tag='GIF', format=fid, kind='image', res=res,
                      streams=streams, convert='gif', limit=GIF_LIMIT),
        QualityOption(label=' · '.join(x for x in ('GIF 动图', '原尺寸', dim) if x) + '（更清楚，文件大一些）', tag='GIF原尺寸',
                      format=fid, kind='image', res=res, streams=streams, convert='gif'),
        QualityOption(label=' · '.join(x for x in ('MP4 视频', dim, fmt_size(size) if size else '大小未知') if x), tag='动图',
                      format=fid, kind='video', res=res, size=size, streams=streams)]


def build_options(info, codec_pref='compat', merge_audio=None, hdr=True):
    """merge_audio：限制哪些音轨可以和视频合并（手机版：MP4 只能配 AAC）；所有音轨仍会列在「仅音频」里。
    hdr=False：不列 HDR / 杜比视界版本（设置里关掉「解析 HDR 版本」）。"""
    if info.get('vd_gallery'):
        return gallery_options(info, codec_pref, merge_audio, hdr)
    if info.get('vd_gif'):
        return gif_options(info)
    formats = info.get('formats') or ([info] if info.get('url') else [])
    duration = info.get('duration')

    images = [f for f in formats if f.get('vcodec') == 'none' and f.get('acodec') == 'none'
              and f.get('ext') in ('jpg', 'jpeg', 'png', 'webp')]
    if images:
        f = images[-1]
        return [QualityOption(label=f'图片 · {f["ext"].upper()}', tag='图片', format=f.get('format_id') or 'best',
                              kind='image', streams=[(f.get('format_id'), 0)])]

    audios = [f for f in formats if _is_audio(f)]
    # 无损 / 杜比音轨只作为单独的音频选项，合并视频时用兼容性好的 AAC/Opus
    special_audios = [f for f in audios if _special_audio(f)]
    merge_audios = [f for f in audios if not _special_audio(f)] or audios
    if merge_audio:
        merge_audios = [f for f in merge_audios if merge_audio(f)]

    def audio_key(f):
        is_aac = (f.get('acodec') or '').startswith('mp4a') or f.get('ext') == 'm4a'
        rate = f.get('abr') or f.get('tbr') or 0
        return (-(f.get('language_preference') or 0) if (f.get('language_preference') or 0) > -1 else 99,
                'drc' in (f.get('format_id') or ''),
                0 if (is_aac or codec_pref in ('quality', 'best')) else 1,
                -rate,
                0 if rate else -formats.index(f))           # 没写码率的（HLS 里单独放的声音）：yt-dlp 把好的排在后面
    best_audio = min(merge_audios, key=audio_key) if merge_audios else None

    # B站的清晰度是官方档位（1080P 高码率 / 1080P 60帧 / 4K / HDR / 杜比视界…），同分辨率也要分开列
    tiered = (info.get('extractor_key') or '').startswith('BiliBili') and any(
        isinstance(f.get('quality'), int) and f.get('format') and _is_video(f) for f in formats)
    # Iwara 提供档名而不一定提供分辨率。只认该站的明确编号，不能把其他站的 source 或直播原画抬到 4K 前。
    iwara = not info.get('is_live') and (info.get('extractor_key') or info.get('extractor') or '').lower() == 'iwara'

    combined = []
    groups = {}
    for f in formats:
        if not _is_video(f):
            continue
        res = short_side(f)
        fps = f.get('fps') or 0
        fps_tag = round(fps) if fps and fps > 32 else 0
        # HDR 和普通版本分开列（同分辨率同帧率，不然 HDR 会被合并掉）；B站的 HDR 本来就是单独的档位
        dr = (f.get('dynamic_range') or 'SDR').upper()
        if not hdr and dr != 'SDR':
            continue
        variant = str(f.get('format_id') or '').lower() if iwara else ''
        if variant not in ('source', 'preview'):
            variant = ''
        if _has_audio(f) and not f.get('has_drm') and variant != 'preview':
            combined.append(f)
        # 抖音的「原画」是作者上传的原始文件，常常比同分辨率的网页版大十倍：单独列一行，两种都能选
        note = '原画' if f.get('format_note') == '原画' else ''
        level = fps_tag
        if not res and isinstance(f.get('quality'), int) and f.get('format_note'):
            # 只给档位名、不给分辨率的（B站直播：超清 / 蓝光 / 原画…）：一个档位一行，从高到低
            note, level = f['format_note'], f['quality']
        key = (f.get('quality') or 0, 0, '', '', '') if tiered else (res, level, '' if dr == 'SDR' else dr, note, variant)
        groups.setdefault(key, []).append(f)
    groups = {k: pick_format(fs, codec_pref, duration) for k, fs in groups.items()}

    options = []
    def video_key(item):
        (res, level, dr, note, variant), _ = item
        return _video_order(res, variant), level, bool(dr), note, variant

    for (_, fps_tag, dr, _note, variant), f in sorted(groups.items(), key=video_key, reverse=True):
        fam = codec_family(f.get('vcodec'))
        res = short_side(f)
        note = f.get('format_note') if f.get('format_note') in ('原画',) else ''
        note_raw = f.get('format_note') or ''
        fid_txt = f.get('format_id') or ''
        if not fid_txt or fid_txt.isdigit() or fid_txt.startswith(('hls', 'dash', 'http')):
            fid_txt = '原画质'           # 看不出分辨率的（如网页嗅探到的单一播放列表）：yt-dlp 给的编号没有意义
        res_txt = f'{res}p{fps_tag or ""}' if res else (
            '带水印版' if 'watermark' in note_raw.lower() else (note_raw or fid_txt))
        if variant:
            note = '原画' if variant == 'source' else '预览'
            if not res:
                res_txt, note = note, ''
        if dr:
            res_txt += ' HDR' if dr == 'HDR10' else f' {dr}'      # HDR10 / HLG / DV（杜比视界）
        tag = f'{note} {res_txt}' if note and note != res_txt else res_txt
        if tiered:
            # B站的档位名：「杜比视界」「HDR 真彩」看不出分辨率，补上；高帧率也标出来（如「4K 超高清 120帧」）
            tag = f['format']
            if not any(ch.isdigit() for ch in tag) and res:
                tag += f' {_res_name(res)}'
            fps = f.get('fps') or 0
            if fps > 32 and '帧' not in tag:
                tag += f' {round(fps)}帧'
        fid = f.get('format_id')
        streams = [(fid, _size(f, duration))]
        rate = _rate(f)
        if _has_audio(f) or not best_audio:
            selector = fid
        else:
            selector = f'{fid}+{best_audio["format_id"]}'
            streams.append((best_audio['format_id'], _size(best_audio, duration)))
            rate = rate + _rate(best_audio) if rate else 0
        total = sum(s for _, s in streams)
        if not rate and total and duration:
            rate = total * 8 / duration / 1000
        parts = [tag]
        if f.get('vd_unconfirmed'):
            parts.append('原画未确认')
        if fam:
            parts.append(_CODEC_LABEL.get(fam, fam))
        if rate:
            parts.append(fmt_rate(rate))
        if total or not info.get('is_live'):
            parts.append(fmt_size(total) if total else '大小未知')
        if not _has_audio(f) and not best_audio:
            parts.append('无音轨')
        options.append(QualityOption(label=' · '.join(parts), tag=tag.replace(' ', ''), format=selector,
                                     kind='video', res=res, size=total, streams=streams, variant=variant))

    # 仅音频：每条音轨都列出来（编码 · 码率 · 大小），无损 / 杜比放最前；同编码同码率的只留一个
    def audio_label(a, sz, ext=None):
        rate = fmt_rate(a.get('abr') or a.get('tbr'))
        ext = a.get('ext', '').upper() if ext is None else ext
        guess = '' if any(a.get(k) for k in ('filesize', 'filesize_approx', 'tbr')) else '约 '        # 见 _size
        size = guess + fmt_size(sz) if sz else '' if info.get('is_live') else '大小未知'
        name = _audio_name(a, info)
        return ' · '.join(x for x in ('仅音频', name, rate, ext if ext != name else '', size) if x)      # 网页里的 .mp3：编码和格式是同一个词

    for a in sorted(special_audios, key=lambda f: -(f.get('tbr') or 0)):
        sz = _size(a, duration)
        lossless = (a.get('acodec') or '').lower().startswith(('flac', 'alac'))
        tag = 'FLAC' if lossless else _audio_name(a, info)
        # 无损音轨下载后转存成 .flac（电脑版用 ffmpeg，不重新编码）
        options.append(QualityOption(label=audio_label(a, sz, 'FLAC' if lossless else None), tag=tag,
                                     format=a['format_id'], kind='audio', size=sz, streams=[(a['format_id'], sz)],
                                     convert='flac' if lossless else ''))
    # 合并视频用的那条（best_audio）排第一；可以和视频合并的音轨受 merge_audio 限制，单独下载不受限
    seen = set()
    plain = [a for a in audios if not _special_audio(f=a)]
    plain.sort(key=lambda f: (f is not best_audio, audio_key(f)))
    for a in plain:
        k = (_audio_name(a, info), round((a.get('abr') or a.get('tbr') or 0) / 8))
        if k in seen:
            continue
        seen.add(k)
        sz = _size(a, duration)
        abr = a.get('abr') or a.get('tbr')
        tag = '音频' if a is best_audio else f'{_audio_name(a, info)}{abr:.0f}k' if abr else _audio_name(a, info)
        options.append(QualityOption(label=audio_label(a, sz), tag=tag, format=a['format_id'], kind='audio', size=sz,
                                     streams=[(a['format_id'], sz)]))
    def transfer(f):
        return (not f.get('acodec'), _size(f, duration) or float('inf'))

    if combined and not audios and not info.get('is_live'):
        # 直链经常不标声音编码，下载后按实际轨道检查。优先选明确带 AAC 的、下载量小的版本。
        candidates = [f for f in combined if not f.get('acodec') or
                      f['acodec'].lower().startswith(('aac', 'mp4a.40')) or f['acodec'].lower() == 'mp4a']
        if candidates:
            f = min(candidates, key=transfer)
            sz = _size(f, duration)
            size = ('约 ' if not f.get('filesize') else '') + fmt_size(sz) if sz else '大小未知'
            check = '，下载后确认音轨' if not f.get('acodec') else ''
            options.append(QualityOption(label=f'仅音频 · 提取 M4A · 需下载视频 {size}{check}', tag='音频',
                                         format=f.get('format_id') or 'best', kind='audio', size=sz,
                                         streams=[(f.get('format_id'), sz)], convert='m4a'))
        else:
            for option in options:
                if option.kind == 'video' and '无音轨' not in option.label:
                    option.label += ' · 暂不支持提取此音轨'
    if formats:
        src = best_audio or min(combined, key=transfer, default=None)
        if src is not None:
            sz = _size(src, duration)
            options.append(QualityOption(label='仅音频 · 转为 MP3', tag='MP3', format=src.get('format_id') or 'best',
                                         kind='audio', size=sz, streams=[(src.get('format_id'), sz)],
                                         convert='mp3'))
    if not options:
        options.append(QualityOption(label='默认', tag='默认', format='best', kind='video'))
    return options
