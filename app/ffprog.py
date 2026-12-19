"""合并、转换时干到哪了、还要多久（电脑版；手机版的同一套在 Format.kt 的 EtaMeter 和 Ffmpeg.kt 里）。

合并音视频、修复封装、转音频格式这些都是 yt-dlp 的后处理器去跑 ffmpeg：它跑完才回来，中间界面上只有一句
「合并音视频…」和来回走的进度条。几小时的合集要等好几分钟，用户不知道是卡住了还是快好了。

办法：给 ffmpeg 加 -progress，它每半秒往一个小文件里添一段（写到片子的第几秒、写了多少字节）；
另开一个线程读这个文件的结尾，报给任务。ffmpeg 的命令、输出和出错时的处理都不动。
"""
import os
import re
import tempfile
import threading
import time

# MP4 写完以后还要把索引挪到文件开头（faststart，整个文件再过一遍），这一步 ffmpeg 不报进度。大约占整个过程这么多
TAIL = 0.2
# 只换封装、不重新编码的后处理器：不知道片子多长时，可以拿「写出来的大小 / 原文件的大小」当进度
COPY = {'Merger', 'FixupM3u8', 'FixupM4a', 'FixupDuplicateMoov', 'FixupStretched', 'FixupTimestamp', 'VideoRemuxer'}
_FASTSTART = ('.mp4', '.m4a', '.mov', '.m4v')


class Eta:
    """从第一次报进度那一刻起，看这段时间干了百分之几，照这个速度估剩下的（这种活速度很稳）。
    不从任务一开始算：前面等合并位置、启动 ffmpeg 要一两秒，算进去的话开头会估大好几倍。
    进度没动的时候（最后挪索引那一步）接着往下倒数。头半秒和头 1% 先不估：那时候一除，数字大得离谱。"""

    def __init__(self, now=time.monotonic):
        self._now = now
        self._t0 = self._end = None
        self._f0 = 0.0
        self.fraction = 0.0

    def update(self, f):
        """干到 f（0 到 1）了 → 还要几秒；还估不出来是 None"""
        t = self._now()
        if f > self.fraction:
            self.fraction = min(f, 1.0)
            if self._t0 is None:
                self._t0, self._f0 = t, self.fraction
            elif t - self._t0 >= 0.5 and self.fraction - self._f0 >= 0.01:
                self._end = t + (t - self._t0) * (1 - self.fraction) / (self.fraction - self._f0)
        if self._end is None:
            return None
        return max(1, int(-(-(self._end - t) // 1)))


def fraction(steps, seconds, size):
    """ffmpeg 进度文件的结尾 → 干到百分之几。优先按时间（转音频、只取声音时大小对不上）；不知道片子多长才按大小"""
    def last(key):
        found = re.findall(rf'(?m)^{key}=(\d+)\s*$', steps or '')
        return float(found[-1]) if found else None
    at, written = last('out_time_us'), last('total_size')
    if at is not None and seconds and seconds > 0:
        value = at / 1e6 / seconds
    elif written is not None and size and size > 0:
        value = written / size
    else:
        value = 0.0
    return min(max(value, 0.0), 1.0)


def left_text(sec):
    """「还要约 12 秒」「还要约 3 分 5 秒」里的那段时间"""
    sec = max(1, int(sec))
    if sec < 60:
        return f'{sec} 秒'
    if sec < 3600:
        return f'{sec // 60} 分' + (f' {sec % 60} 秒' if sec % 60 else '')
    return f'{sec // 3600} 小时' + (f' {sec // 60 % 60} 分' if sec // 60 % 60 else '')


def post_text(progress, left):
    """任务卡片上跟在「合并音视频」后面的进度：「 43% · 还要约 12 秒」。还不知道干到哪了是空的"""
    if not progress or progress <= 0:
        return ''
    return f' {min(int(progress * 100), 99)}%' + (f' · 还要约 {left_text(left)}' if left else '')


def _tail(path, size=600):
    try:
        with open(path, 'rb') as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - size))
            return f.read().decode('utf-8', 'replace')
    except OSError:
        return ''


def install():
    """给 yt-dlp 跑 ffmpeg 的后处理器打补丁（整个程序只打一次）"""
    from . import extractors
    extractors.install_once('ffprog', _install)


def _install():
    from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor
    if getattr(FFmpegPostProcessor, '_vd_ffprog', False):
        return
    run = FFmpegPostProcessor.real_run_ffmpeg

    def real_run_ffmpeg(self, input_path_opts, output_path_opts, **kw):
        report = self.get_param('vd_post_progress')
        inputs = [p for p, _ in input_path_opts if p]
        if not report or not inputs or self.basename != 'ffmpeg':
            return run(self, input_path_opts, output_path_opts, **kw)
        try:
            fd, steps = tempfile.mkstemp(prefix='vd_', suffix='.ffprog')
            os.close(fd)
        except OSError:
            return run(self, input_path_opts, output_path_opts, **kw)
        # -progress 是全局选项，放在第一个输入的选项里（排在它的 -i 前面）
        first, opts = next((i, o) for i, (p, o) in enumerate(input_path_opts) if p)
        patched = list(input_path_opts)
        patched[first] = (patched[first][0], ['-progress', self._ffmpeg_filename_argument(steps), *opts])
        size = 0
        for p in inputs:
            try:
                size += os.path.getsize(p)
            except OSError:
                pass
        tail = any(str(p).lower().endswith(_FASTSTART) for p, _ in output_path_opts if p)
        done = threading.Event()

        def watch():
            while not done.wait(0.3):
                try:
                    report({'pp': self.pp_key(), 'steps': _tail(steps), 'size': size, 'tail': tail})
                except Exception:  # noqa: BLE001  报进度出什么岔子都不能碍着 ffmpeg
                    return
        threading.Thread(target=watch, daemon=True, name='ffprog').start()
        try:
            return run(self, patched, output_path_opts, **kw)
        finally:
            done.set()
            try:
                os.remove(steps)
            except OSError:
                pass

    FFmpegPostProcessor.real_run_ffmpeg = real_run_ffmpeg
    FFmpegPostProcessor._vd_ffprog = True
