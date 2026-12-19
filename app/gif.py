"""把一小段没有声音的视频（X 的动图）转成 GIF（电脑版用 ffmpeg；手机版是 GifMaker.kt，规则一样）。

用户在 X 上传 GIF 时，X 就把它转成了 MP4，原来的 GIF 没有留下，只能再转回来。
QQ、微信里太大的 GIF 别人看到的只是一张静图，所以默认压到 1 MB 以内：
先减颜色（256 → 128，几乎看不出来），再降帧率（最低 10 帧），最后才缩小尺寸，直到够小。
"""
import json
import os
import subprocess
from . import render_files

from .proc_job import run_ffmpeg

LIMIT = 1_000_000
MAX_FPS = 25           # GIF 的帧间隔以 1/100 秒计，间隔太短时各家软件放出来的速度不一样；25 帧（4/100 秒）最稳
MIN_FPS = 10
MIN_SIDE = 100         # 短边最小缩到这么大
TRIES = 8
_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def first_try(w, h, fps, duration, limit):
    """第一次用什么（颜色数, 帧率, 缩小到几分之几）：一看就会超很多的直接从小的开始，少试几次"""
    colors, fps, scale = 256, min(fps or 15.0, MAX_FPS), 1.0
    over = w * h * fps * duration * 0.3 / limit if limit else 0         # 估计的大小是上限的几倍：一般每个像素 0.3 字节
    return shrink(colors, fps, scale, over / 2) if over > 4 else (colors, fps, scale)


def shrink(colors, fps, scale, over):
    """现在是上限的 over 倍（大于 1）：下一次用什么"""
    if colors > 128:
        colors, over = 128, over * 0.78
    if over > 1 and fps > MIN_FPS:
        new = max(MIN_FPS, fps / over)
        over *= (new / fps) ** 0.8          # 帧少了，前后两帧差得更多：省下来的比帧数少一点
        fps = new
    if over > 1:
        scale *= 0.96 / over ** 0.5
    return colors, fps, scale


def note(w, h, fps, gw, gh, gif_fps):
    """压小以后画面明显变差时要告诉用户的话（没差多少就是空的）。手机版 GifMaker.kt 里有一样的。"""
    cuts = [f'画面从 {w}×{h} 缩小到 {gw}×{gh}'] if gw < w * 0.85 else []
    if fps and gif_fps < fps * 0.7:
        cuts.append(f'每秒 {fps:.0f} 帧减到 {gif_fps:.0f} 帧')
    if not cuts:
        return ''
    return (f'为了压到 1 MB 以内，{"、".join(cuts)}。想要更清楚的：重新选「原尺寸」；'
            '或者下载「MP4 视频」，交给 ChatGPT、Claude 这类 AI，让它转成 GIF 并压缩')


def _probe(ffmpeg, src):
    out = subprocess.run([os.path.join(os.path.dirname(ffmpeg), 'ffprobe.exe'), '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                          'stream=width,height,avg_frame_rate:format=duration', '-of', 'json', src],
                         capture_output=True, creationflags=_NO_WINDOW, timeout=60).stdout
    d = json.loads(out)
    s = d['streams'][0]
    a, _, b = str(s.get('avg_frame_rate') or '0/1').partition('/')
    return (int(s['width']), int(s['height']), float(a) / float(b or 1) if float(b or 1) else 0.0,
            float((d.get('format') or {}).get('duration') or 0))


def make(ffmpeg, src, dst, limit=LIMIT, should_stop=None, *, original=None):
    """转成 GIF 存到 dst。limit：压到多少字节以内，0 = 不压（原尺寸）。
    只在传入本任务旧成品的签名 original 时允许覆盖。
    返回 (宽, 高, 字节数, 要告诉用户的话)；被取消时抛 InterruptedError。"""
    src = os.path.abspath(src)
    w, h, src_fps, duration = _probe(ffmpeg, src)
    if not w or not h:
        raise RuntimeError('读不出视频的画面')
    colors, fps, scale = first_try(w, h, src_fps, duration, limit)
    work = render_files.work_dir(dst, 'vd_gif_')
    files = render_files.RenderFiles(work, dst, original)
    base = [ffmpeg, '-nostdin', '-hide_banner', '-v', 'error', '-y', '-i', src]
    try:
        palette = files.reserve('pal.png')
        result = files.reserve('out.gif')
        for n in range(TRIES):
            scale = min(1.0, max(scale, MIN_SIDE / min(w, h)))
            gw, gh = max(1, round(w * scale)), max(1, round(h * scale))
            vf = ([f'fps={fps:.3f}'] if fps < src_fps * 0.98 else []) + \
                ([f'scale={gw}:{gh}:flags=lanczos'] if scale < 1 else [])
            # 先算调色板再转（两遍）：一遍做完要把所有画面都留在内存里
            files.check(palette)
            run_ffmpeg([*base, '-vf', ','.join(vf + [f'palettegen=max_colors={colors}']), '-frames:v', '1', '-update', '1',
                        'pal.png'], work, should_stop)
            files.check(palette)
            files.check(result)
            run_ffmpeg([*base, '-i', 'pal.png', '-lavfi', (','.join(vf) if vf else 'null') +
                        '[v];[v][1:v]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle', '-loop', '0', 'out.gif'],
                       work, should_stop)
            files.check(result)
            size = os.path.getsize(result)
            if not limit or size <= limit or n == TRIES - 1 or (fps <= MIN_FPS and min(gw, gh) <= MIN_SIDE):
                break
            colors, fps, scale = shrink(colors, fps, scale, size / limit)
        files.publish(result)
        return gw, gh, size, note(w, h, min(src_fps, MAX_FPS), gw, gh, fps) if limit else ''
    finally:
        files.close()
