"""电脑版下载队列、进度与收尾。"""
import copy
import glob
import os
import re
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from .. import danmaku, fastdl, ffprog, fragfix, core
from ..config import ffmpeg_dir
from .redaction import redact


LIVE_CUT = '直播断开了（对方下播，或者网络断了），录到的已经存好'
LIVE_REFUSED = '刚录了几秒服务器就断开了：可能正好下播，也可能这个网站不让别的软件录（虎牙、斗鱼就是这样）'
_EMBED_EXTS = {'mp4', 'm4a', 'm4v', 'mov', 'mp3', 'mkv', 'mka', 'ogg', 'opus', 'flac'}

# 重新解析后要沿用原来的：这些决定了文件名（标题、作者、ID）和它是哪个视频（下载记录、分区）。
# 文件名一变，已经下了一半的 .part 就续不上了，只能从头下（比如 YouTube 给同一个视频轮流试几个标题）
_IDENTITY_KEYS = ('title', 'fulltitle', 'id', 'display_id', 'uploader', 'uploader_id', 'channel', 'channel_id',
                  'creator', 'extractor', 'extractor_key', 'webpage_url', 'original_url')


def _stream_ids(option):
    return [fid for fid, _ in option.streams or []] + [x for x in re.split(r'[+/]', option.format or '') if x]


def _file_size(path):
    try:
        return os.path.getsize(path) if path else 0
    except OSError:
        return 0


def _sniffed(info):
    """网页嗅探到的资源（见 page_sniff.extra_for）：webpage_url 是网页地址，拿它重新解析没有用"""
    return str(info.get('id') or '').startswith('sniff_')


def _final_ext(task):
    """下载完成后文件的扩展名（用来判断能不能嵌入封面）。"""
    if task.option.convert:
        return task.option.convert
    if '+' in task.option.format or task.live:
        return 'mp4'
    fmt = next((f for f in task.video.info.get('formats') or [] if f.get('format_id') == task.option.format),
               task.video.info)
    return (fmt.get('ext') or '').lower()


class _Stopped(Exception):
    """图文下载中途被暂停 / 取消"""


class DownloadManager:
    def __init__(self, get_settings, on_update, log):
        self.get_settings = get_settings
        self.on_update = on_update      # 回调(task)，在下载线程中调用
        self.log = log
        self.tasks = []
        self._lock = threading.RLock()
        self._running = 0
        self._slots = threading.Condition(self._lock)
        self._local = set()       # 已让出下载名额，仍是活动任务
        self._merging = set()     # 正在本地合并，另设上限
        self._returning = {}      # 合并后需再联网，按顺序优先于新任务

    # 队列控制 ----------------------------------------------------------
    def add(self, task):
        if not task.downloaded:
            task.total = task.estimated_size()
        with self._lock:
            self.tasks.append(task)
        self.on_update(task)
        self._schedule()

    def restore(self, task):
        """恢复上次未完成的任务（已暂停，不自动开始）。"""
        if task.section and not task.downloaded:
            task.total = task.estimated_size()
        with self._lock:
            self.tasks.append(task)
        self.on_update(task)

    def _transition(self, task, status=None, **changes):
        """状态、停止请求和对应数据一起改。判断旧状态的调用方也持有这把锁，通知、磁盘操作在锁外。"""
        with self._lock:
            for key, value in changes.items():
                setattr(task, key, value)
            if status is not None:
                task.status = status

    def pause(self, task):
        with self._lock:
            if task.status == core.QUEUED:
                self._transition(task, core.PAUSED)
            elif task.status == core.RUNNING and not task._stop:
                self._transition(task, _stop='finish' if task.live else 'pause')
            else:
                return
        self.on_update(task)

    def pause_for_exit(self):
        with self._lock:
            for task in self.tasks:
                if task.status == core.QUEUED:
                    self._transition(task, core.PAUSED)
                elif task.status in (core.RUNNING, core.MERGING) and not task._stop:
                    self._transition(task, _stop='pause')
            self._slots.notify_all()

    def resume(self, task):
        with self._lock:
            if task.status not in (core.PAUSED, core.FAILED, core.CANCELED) or not task._settled.is_set():
                return
            self._transition(task, core.QUEUED, _stop=None, error='', error_raw='')
        self.on_update(task)
        self._schedule()

    def cancel(self, task):
        with self._lock:
            cleanup = task.status in (core.QUEUED, core.PAUSED, core.FAILED)
            if cleanup:
                self._transition(task, core.CANCELED)
                task._settled.clear()
            elif task.status in (core.RUNNING, core.MERGING):
                self._transition(task, _stop='cancel')
                self._slots.notify_all()
            else:
                return
        if cleanup:
            try:
                self._cleanup_partial(task)
            finally:
                task._settled.set()
        self.on_update(task)

    def remove(self, task):
        with self._lock:
            if task in self.tasks and task.status not in (core.RUNNING, core.MERGING):
                self.tasks.remove(task)
                return True
        return False

    def _schedule(self):
        limit = self.get_settings().max_concurrent
        started = []
        with self._lock:
            self._slots.notify_all()  # 设置里的并发数也可能刚发生变化
            while True:
                # 最多多留一批在本地处理，不能因合并慢无限堆积线程和临时文件。
                room = self._running + len(self._returning) < limit and self._running + len(self._local) < 2 * limit
                # 录直播的马上开始、不占名额：等别的下完再录就错过了，而它一录可能好几个小时，别的也不能干等着
                task = next((t for t in self.tasks if t.status == core.QUEUED and (t.live or room)), None)
                if not task:
                    break
                self._transition(task, core.RUNNING)
                task._settled.clear()
                task._slot = not task.live      # 录的中途可能重新解析出「已经下播」的信息：开始时怎么算，结束时就怎么还
                self._running += task._slot
                started.append(task)
        for task in started:
            self.on_update(task)
            threading.Thread(target=self._worker, args=(task,), daemon=True, name=f'dl-{task.id}').start()

    def _local_merge(self, task):
        # 只对单个普通视频的分离音视频流让位。单流 finished 和下载前的处理器都太早。
        ids = [fid for fid, _ in task.option.streams]
        if (not getattr(task, '_slot', False) or task.section or task.live or task.option.kind != 'video'
                or 'entries' in task.video.info or len(ids) != 2 or task.option.format != f'{ids[0]}+{ids[1]}'
                or ',' in task.option.format):
            return
        with self._slots:
            task._slot = False
            self._running -= 1
            self._local.add(task)
            wait = len(self._merging) >= self.get_settings().max_concurrent
            if wait:
                task.stage = '等待合并'
            else:
                self._merging.add(task)
        if wait:
            self.on_update(task)
        self._schedule()
        with self._slots:
            if wait:
                self._slots.wait_for(lambda: task._stop or len(self._merging) < self.get_settings().max_concurrent)
                self._merging.add(task)
            if task._stop:
                raise core.yt().DownloadCancelled()
            task.stage = '合并音视频'

    def _network_again(self, task):
        """合并后要取附件、探测或重试时，先腾出合并位置，再等下载名额，避免互相等。"""
        if getattr(task, '_slot', None) is not False:  # 已有下载名额，或者是没有经过调度的独立附件任务
            return True
        with self._slots:
            if task not in self._local:
                return True
            self._merging.discard(task)
            self._returning[task] = None
            task.stage = '等待下载'
            self._slots.notify_all()
        self.on_update(task)
        with self._slots:
            self._slots.wait_for(lambda: task._stop or (next(iter(self._returning)) is task
                                 and self._running < self.get_settings().max_concurrent))
            del self._returning[task]
            self._slots.notify_all()
            if task._stop:
                return False
            self._local.remove(task)
            task._slot = True
            self._running += 1
            self._transition(task, core.RUNNING, stage='正在连接')
            return True

    def _fail_task(self, task, *, error, error_raw, trace='', **changes):
        error, error_raw, trace = redact(error), redact(error_raw), redact(trace)
        self._transition(task, core.FAILED, error=error, error_raw=error_raw, **changes)
        # 用 app.log 的打码格式写一条，不多弹提示，也不重复发送到界面日志。
        detail = trace or (error_raw if error_raw != error else '')
        core._task_log.error('[任务%s] 下载失败：%s%s', task.id, error, ('\n' + detail) if detail else '')

    def _worker(self, task):
        try:
            self._download(task)
        except Exception as exc:  # 初始化、重解析或收尾也可能在下载循环之外抛错
            hint, raw = core.friendly_error(exc, task.video.url)
            self._fail_task(task, error=hint, error_raw=raw, speed=0, eta=None, retry='', trace=traceback.format_exc())
        finally:
            with self._lock:
                self._running -= task._slot
                task._slot = False
                self._local.discard(task)
                self._merging.discard(task)
                self._returning.pop(task, None)
                self._slots.notify_all()
                task._settled.set()
            try:
                self.on_update(task)
            finally:
                self._schedule()

    # 实际下载 ----------------------------------------------------------
    @staticmethod
    def _outtmpl(task, s):
        from ..task_files import output_template
        return output_template(task, s, core._now_name)

    def _build_opts(self, task, logger):
        s = self.get_settings()
        opts = core.base_options(s, logger)
        os.makedirs(task.out_dir, exist_ok=True)
        opts.update({
            'format': task.option.format,
            'outtmpl': {'default': self._outtmpl(task, s)},
            'concurrent_fragment_downloads': s.fragment_threads,
            'vd_connections': s.connections,                # 直链格式多连接下载（见 fastfd.py）
            'vd_should_stop': lambda: bool(task._stop),     # 多连接下载时暂停 / 取消马上生效
            'vd_on_stall': lambda: self._stalled(task),
            'continuedl': True,
            'progress_hooks': [lambda d: self._on_progress(task, d)],
            'postprocessor_hooks': [lambda d: self._on_postprocess(task, d)],
            'vd_post_progress': lambda d: self._on_post_progress(task, d),     # 合并、转换干到哪了，见 ffprog.py
            'merge_output_format': 'mp4',
            # 杜比视界的标记要加 -strict unofficial 才会写进 MP4；不加的话 ffmpeg 悄悄丢掉它，存下来只是普通 HDR
            'postprocessor_args': {k: ['-strict', 'unofficial'] for k in ('merger+ffmpeg_o', 'embedthumbnail+ffmpeg_o')},
            'external_downloader_args': {'ffmpeg_o': ['-strict', 'unofficial']},      # 只下一段时是 ffmpeg 直接下载
            'vd_cancel': lambda: bool(task._stop) and not task.live,
            'vd_frag': task._frag,                           # 分片下不下来时怎么办，见 fragfix.py
        })
        if not (task.live or task.section):
            info = task.video.info
            selected = {fid for fid, _ in task.option.streams or () if fid}
            # 清单不一定以 .m3u8 结尾。只认解析器给出的 HLS 地址，不碰普通直链、分片和密钥。
            manifests = {f['url'] for f in info.get('formats') or [info]
                         if f.get('url') and (f.get('protocol') or '').startswith('m3u8')
                         and (not selected or f.get('format_id') in selected)}
            if manifests:
                def retry(n, total):
                    task.retry, task.speed, task.eta = f'读取播放列表中断，正在重试（{n}/{total}）', 0, None
                    self.on_update(task)
                    return not self._wait(task, core._retry_sleep(n - 1))
                opts.update(vd_manifests=manifests, vd_manifest_retry=retry)
        ffprog.install()
        if task.overwrite:
            opts['overwrites'] = True
        if task.section:
            # 只下载一段：yt-dlp 交给 ffmpeg 按时间跳转读取，不用下完整视频
            from yt_dlp.utils import download_range_func
            opts['download_ranges'] = download_range_func(None, [tuple(task.section)])
            opts['force_keyframes_at_cuts'] = task.precise
        if task.section or task.live:
            from .. import ffdl
            ffdl.install()              # 这两种由 ffmpeg 直接下载：有进度，随时能停
        if task.live:
            opts.update(external_downloader={'http': 'ffmpeg'}, nopart=True, merge_output_format='ts',
                        vd_finish=lambda: self._finishing(task))
        if task.option.convert == 'm4a':
            # 下载器只负责临时视频，取音轨后才有能保存、分享或备份的文件。
            return opts
        embed = s.embed_cover and bool(task.video.info.get('thumbnail')) and task.option.kind != 'image' \
            and _final_ext(task) in _EMBED_EXTS
        pps = []
        if task.live and not task.option.convert:
            pps.append({'key': 'FFmpegVideoRemuxer', 'preferedformat': 'mp4'})
        if task.save_cover or embed:
            # 封面先转成 JPG（yt-dlp 负责请求头/代理，ffmpeg 负责把 webp 等转成 jpg）
            opts['writethumbnail'] = True
            pps.append({'key': 'FFmpegThumbnailsConvertor', 'format': 'jpg', 'when': 'before_dl'})
        if task.option.convert and task.option.kind == 'audio':
            pps.append({'key': 'FFmpegExtractAudio', 'preferredcodec': task.option.convert, 'preferredquality': '0'})
        if embed:
            # 写进 MP4/MP3 后，资源管理器的缩略图和播放器里都能看到封面；勾选了「保存封面」时保留 JPG
            pps.append({'key': 'EmbedThumbnail', 'already_have_thumbnail': task.save_cover})
        if pps:
            opts['postprocessors'] = pps
        if task.option.convert and task.option.kind == 'audio':
            opts['final_ext'] = task.option.convert
        return opts

    def _finishing(self, task):
        """录直播时点了「结束录制」没有。只回答一次「是」：之后就是正常的收尾，不算用户要停下来"""
        with self._lock:
            if task._stop != 'finish':
                return False
            self._transition(task, _stop=None, stage='正在保存', ended=True)
        return True

    # 下载地址过期（403 / 404 / expired）就用原网址重新解析、接着下。几十 GB 的 8K 视频要下好几个小时，
    # YouTube 的地址几个小时就失效，一次下载里会遇到好几回：中间下到了新数据就不算次数；
    # 一直下不动的话最多连着重新解析 2 次，一个任务总共最多 20 次
    REPARSE_IDLE, REPARSE_MAX = 2, 20
    _EXPIRED_RE = re.compile(r'HTTP Error 4(?:03|04|10)|(?<!certificate has )expired|Requested format|'
                             + re.escape(fastdl.PAGE_TEXT) + '|' + re.escape(fragfix.CHANGED), re.I)
    _LOCKED_RE = re.compile(r'WinError 32|being used by another process|另一个程序正在使用此文件', re.I)

    @staticmethod
    def _source(task):
        import hashlib
        import json
        info = task.video.info
        key = [task.video.url, info.get('id'), info.get('vd_source_id'), info.get('webpage_url'),
               task.option.selection, task.pick, task.section]
        return hashlib.sha256(json.dumps(key, default=str).encode()).hexdigest()

    def _checkpoint(self, task, step, **extra):
        # 只留弹幕版时主文件会改名，封面仍用处理前的名字。整组共用原来的重名序号。
        original = task.recovery.get('original', task.filepath)
        task.recovery = dict(step=step, source=self._source(task), path=task.filepath, original=original,
                             burned=task.burned_path, xml=task.danmaku_xml, note=task.note, **extra,
                             attachments={p: k for p, k in task.attachments.items() if os.path.isfile(p)})

    def _complete_local(self, task, logger):
        from .. import extractors
        if task.recovery['step'] == 'fix':
            if task.video.info.get('extractor_key') == 'Twitter' and task.filepath.lower().endswith('.mp4'):
                task.files.check(task.filepath)
                if extractors.fix_mp4_ctts(task.filepath):
                    task.files.finished(task.filepath, changed=True)
                    self.log('info', f'[任务{task.id}] 已修正 X 视频文件里的一处格式错误（不改的话安卓手机的相册放不了）')
            self._checkpoint(task, 'gif')
        if task.recovery['step'] == 'gif':
            if task.option.convert == 'gif':
                if os.path.lexists(os.path.splitext(task.filepath)[0] + '.gif'):
                    raise OSError('临时 GIF 文件已占用，已保留原视频，请检查所在文件夹')
                self._make_gif(task)
            self._checkpoint(task, 'extras')
        if task.recovery['step'] in ('extras', 'burn', 'embed'):
            if task.recovery['step'] == 'extras':
                self._download_extras(task, logger)
            else:
                self._finish_extras(task, task.recovery['subs'], task.recovery['autos'])
            self._checkpoint(task, 'publish')
        task.files.publish(task, task.recovery.get('original', task.filepath))
        task.recovery = {}

    def _retry_local(self, task, logger):
        rec = task.recovery
        try:
            if rec['source'] != self._source(task):
                raise OSError('来源或选择已变化，已保留原文件，请重新解析')
            task.files.reopen(rec['path'], [p for p in (rec['burned'], rec['xml'], *rec['attachments']) if p])
            task.filepath, task.burned_path, task.danmaku_xml = rec['path'], rec['burned'], rec['xml']
            task.attachments, task.note = rec['attachments'].copy(), rec['note']
            if task._stop:
                raise core.yt().DownloadCancelled()
            self._complete_local(task, logger)
            self._finish(task)
        except core.yt().DownloadCancelled:
            if self._stopped(task):
                self._cleanup_partial(task)
        except Exception as exc:
            hint, raw = core.friendly_error(exc, task.video.url)
            self._fail_task(task, error=hint, error_raw=raw)

    def _download(self, task):
        task.outputs, task.attachments = None, {}
        task.stage, task.error, task._stream_progress = '', '', {}
        task.speed, task.eta = 0, None
        task.recorded, task.ended, task.began = 0.0, False, core._now_name()       # 中途重新解析、重试时名字不变，不会留下两份封面
        if task.option.kind == 'gallery':
            return self._download_gallery(task)
        if not task.live:
            task.stage = '正在连接'         # 选下载节点、连服务器要一两秒到十几秒：别只显示一个 0%
        logger = core._Logger(self.log, f'[任务{task.id}] ', _stream_ids(task.option))
        if task.recovery:
            return self._retry_local(task, logger)
        info = task.video.info
        y = core.yt()
        core.site_cookies_fresh(info.get('webpage_url') or task.video.url, self.log)
        if task.refresh_source:
            try:
                info = self._reparse(task, info, logger)
            except Exception as exc:
                if not task._stop:
                    hint, raw = core.friendly_error(exc, task.video.url)
                    self._fail_task(task, error=hint, error_raw=raw)
                    return
            if task._stop:
                if self._stopped(task):
                    self._cleanup_partial(task)
                return
            task.refresh_source = False
        reparsed = idle = locked = 0
        mark = -1
        first_name = remux = ''
        # 「已存在」只认第一次尝试、而且之前没下过：接着下 / 重试时 yt-dlp 说「已经下载过」的，是这个任务自己
        # 刚下好的部分（比如 .part 下完了、改名时被占用，重试时 yt-dlp 发现它是完整的）
        resumed = bool(task.downloaded)
        task.retry = task.note = ''

        def on_retry(text, n, total):
            if task._stop:               # 一直收不到数据时没有进度回调，暂停 / 取消靠这里马上停下来
                raise y.DownloadCancelled
            # 别的分片还在下的时候不显示（一闪而过）：有一会儿没收到数据了才说
            if time.monotonic() - task._last_data > 2:
                task.retry = f'{core.retry_reason(text)}，正在重试（{n}/{total}）'
                task.speed, task.eta = 0, None
                self.on_update(task)
        logger.on_retry = on_retry
        while True:
            if not self._network_again(task):
                break
            t0 = time.monotonic()
            staged = False
            task.filepath = task.burned_path = task.danmaku_xml = ''
            task.extras, task.attachments, task.subs_embedded = [], {}, False
            task._frag.next_round()      # 上一轮一直下不下来的分片，这一轮再不行就跳过（见 fragfix.py）
            try:
                with core.new_ydl(self._build_opts(task, logger)) as ydl:
                    extract = task.option.convert == 'm4a'
                    task._expected_name = ydl.prepare_filename({**info, 'ext': 'm4a'} if extract else info)
                    first_name = first_name or task._expected_name
                    staged = task.files.watch(ydl, task) and not extract
                    if task.live:
                        remux = os.path.splitext(task._expected_name)[0] + '.mp4'
                        if os.path.lexists(remux):
                            remux = ''
                    job = copy.deepcopy(info)
                    for host in core.pick_fast_urls(job, [fid for fid, _ in task.option.streams], ydl):
                        self.log('info', f'[任务{task.id}] 已选用较快的下载节点 {host}')
                    try:
                        result = ydl.process_ie_result(job, download=True)
                    finally:
                        task.files.collect()
                path = (result.get('requested_downloads') or [{}])[0].get('filepath') or result.get('filepath')
                if extract:
                    task.filepath = ''
                    try:
                        task.filepath = self._extract_audio(task, path)
                    except InterruptedError:
                        raise y.DownloadCancelled() from None
                    finally:
                        if task._stop != 'pause':
                            task.files.cleanup()
                elif path:
                    task.filepath = path
                    if staged:
                        task.files.finished(path)
                if task.save_cover:
                    for item in [result, *(result.get('requested_downloads') or [])]:
                        for thumb in item.get('thumbnails') or []:
                            if thumb.get('filepath'):
                                if staged and os.path.isfile(thumb['filepath']):
                                    task.files.finished(thumb['filepath'])
                                task.attachments[thumb['filepath']] = 'cover'
                task.retry = ''
                if task.live:
                    task.note = '' if task.ended else LIVE_CUT if time.monotonic() - t0 > 20 else LIVE_REFUSED
                else:
                    task.note = task._frag.note(task.video.duration or info.get('duration'))
                if task.note and not task.live:
                    self.log('warning', f'[任务{task.id}] {task.note}（跳过的分片：'
                                        f'{"、".join(str(n) for _s, n in sorted(task._frag.missing))}）')
                self._drop_old_partials(task, first_name)
                if staged:
                    self._checkpoint(task, 'fix')
                    self._complete_local(task, logger)
                elif not extract:
                    self._download_extras(task, logger)
                self._finish(task, task.live and logger.already_downloaded and not (resumed or locked or reparsed))
                return
            except y.DownloadCancelled:
                break
            except Exception as e:  # noqa: BLE001 - 任何异常都要回到界面
                error = e
                # 直播录好了、只是没能转成 MP4：TS 一样能放，不能算失败（没法重录）。正好断开时点了「结束录制」的也算
                if task.live and task._stop != 'cancel' and _file_size(task._expected_name):
                    self.log('warning', f'[任务{task.id}] 录好的直播没有转成 MP4：{e}')
                    try:
                        if remux:
                            os.remove(remux)        # 转了一半的，放不了
                    except OSError:
                        pass
                    task.filepath, task.note = task._expected_name, '没能转成 MP4，存成了 .ts 文件（PotPlayer、VLC 能放）'
                    self._finish(task)
                    return
                if task._stop:
                    break
                # 只是封面嵌入失败时视频本身已经下好了，不算失败
                if 'Thumbnail' in str(e) and task.filepath and os.path.exists(task.filepath):
                    self.log('warning', f'[任务{task.id}] 封面嵌入失败（视频已下载）：{e}')
                    if staged:
                        task.files.publish(task, task.filepath)
                    self._finish(task)
                    return
            if task._frag.offline and task._frag.reconnect and not task.live:
                if not self._network_again(task):
                    break
                # 分片请求和之前成功的地址都没连上。等待原地址恢复，不推进缺片或重新解析计数。
                task.retry, task.speed, task.eta = '网络没有反应，正在重新连接', 0, None
                self.on_update(task)
                with core.new_ydl(self._build_opts(task, logger)) as check:
                    while not self._wait(task, 5):
                        if fragfix.probe(check, *task._frag.reconnect) != 'disconnected':
                            break
                task.retry = ''
                if task._stop:
                    break
                continue
            if task.recovery:
                hint, raw = core.friendly_error(error, task.video.url)
                self._fail_task(task, error=hint, error_raw=raw, retry='', speed=0, eta=None)
                return
            text = str(error)
            # 文件被别的程序短暂占着（杀毒软件在检查刚写完的文件之类）：等一下再试，已经下好的部分不会重下
            if locked < 2 and self._LOCKED_RE.search(text):
                locked += 1
                self.log('warning', f'[任务{task.id}] 文件被别的程序占用，{3 * locked} 秒后重试：{text[:160]}')
                if self._wait(task, 3 * locked):
                    break
                continue
            if task.downloaded > mark:
                idle = 0
            mark = task.downloaded
            expired = isinstance(error, fastdl.ChangedStream) or (
                (isinstance(error, y.DownloadError) or fastdl.PAGE_TEXT in text) and self._EXPIRED_RE.search(text))
            if expired and info.get('webpage_url'):
                if _sniffed(info):
                    # 网页里找到的地址：webpage_url 是网页本身，拿它重新解析没有用，要回到网页重新找一次
                    # （只是某几片没有的话，先跳过它们试试：下面的 can_skip）
                    if not task._frag.can_skip():
                        self._fail_task(task, error='下载地址可能已经过期：回到网页重新找一次视频（重新嗅探）',
                                         error_raw=text, speed=0, eta=None)
                        return
                elif idle < self.REPARSE_IDLE and reparsed < self.REPARSE_MAX:
                    if not self._network_again(task):
                        break
                    idle += 1
                    reparsed += 1
                    self.log('warning', f'[任务{task.id}] 下载地址可能已过期，重新解析后接着下'
                                        f'（第 {reparsed} 次）：{text[:160]}')
                    try:
                        info = self._reparse(task, info, logger)
                    except Exception as e:  # noqa: BLE001
                        error = e
                        if task._stop:
                            break
                    else:
                        if task._stop:
                            break
                        continue
            if isinstance(error, y.DownloadError) and task._frag.can_skip():
                # 就差这几片一直下不下来（拿新地址试过了，或者是网页里找到的地址、没法换）：再来一轮，还是不行就跳过它们，把视频下完
                self.log('warning', f'[任务{task.id}] 分片 {task._frag.dead_text()} 一直下不下来，再试一次，'
                                    f'还是不行就跳过：{text[:160]}')
                continue
            msg, raw = core.friendly_error(error, task.video.url)
            self._fail_task(task, retry='', error=msg, error_raw=raw, speed=0, eta=None)
            return
        # 被暂停或取消
        if self._stopped(task):
            self._cleanup_partial(task)
            self._drop_old_partials(task, first_name)

    def _stopped(self, task):
        with self._lock:
            canceled = task._stop == 'cancel'
            self._transition(task, core.CANCELED if canceled else core.PAUSED, speed=0, eta=None)
            return canceled

    GALLERY_WORKERS = 4

    def _download_gallery(self, task):
        """图文：几张图同时下（不经过 yt-dlp 的格式选择），存进以标题命名的文件夹（只有一张图时直接存成一个文件）。
        已经下好的跳过：暂停后继续 = 接着下还没下的；取消 = 删掉这次下的。"""
        info = task.video.info
        s = self.get_settings()
        logger = core._Logger(self.log, f'[任务{task.id}] ')
        jobs = core.gallery_files(info, task.option.format == 'gallery+live', task.pick, s.codec_preference)
        if not jobs:
            self._fail_task(task, error='这个图文里没有找到图片', error_raw='')
            return
        core.site_cookies_fresh(info.get('webpage_url') or task.video.url, self.log)
        lock = threading.Lock()
        got = {'bytes': 0, 'done': 0, 'new': 0, 'last': 0.0}
        created, errors, pending = [], [], []
        outputs = {}

        def record(job, path, existing=False):
            index, live = job[0], job[4]
            outputs[index, live] = task.files.output(path, 'live' if live else 'image', index, existing)

        t0 = time.monotonic()
        try:
            with core.new_ydl(core.base_options(s, logger)) as ydl:
                paths, target = core.gallery_paths(ydl, info, task.video.title, self._outtmpl(task, s), jobs)
                task._expected_name = target
                ydl.vd_gallery_files = True
                for job, path in zip(jobs, paths):
                    have = '' if task.overwrite else core.existing_variant(path, video=job[4])
                    if have:
                        record(job, have, existing=True)
                        got['bytes'] += _file_size(have)
                        got['done'] += 1
                    else:
                        pending.append((job, path))
                parent = os.path.dirname(paths[0])
                try:
                    os.makedirs(parent)
                    task._new_gallery_dir = parent
                except FileExistsError:
                    if not os.path.isdir(parent):
                        raise

                def report(force=False):
                    now = time.monotonic()
                    if not force and now - got['last'] < 0.25:
                        return
                    got['last'] = now
                    n = len(jobs)
                    task.progress = got['done'] / n
                    task.downloaded = got['bytes']
                    task.total = int(got['bytes'] * n / got['done']) if got['done'] else 0
                    task.speed = int(got['new'] / max(now - t0, 0.5))
                    task.stage = f'{got["done"]}/{n} 个文件'
                    self.on_update(task)

                def on_bytes(k):
                    with lock:
                        got['bytes'] += k
                        got['new'] += k
                    report()

                def one(job, path):
                    _i, urls, headers, _ext, _live = job
                    _n, final = core.fetch_file(ydl, urls, headers, path, on_bytes, lambda: bool(task._stop))
                    with lock:
                        got['done'] += 1
                        created.append(final)
                        record(job, final)
                        task.files.remember(final)
                    report()

                report(force=True)
                if pending:
                    with ThreadPoolExecutor(max_workers=self.GALLERY_WORKERS, thread_name_prefix=f'gal-{task.id}') as pool:
                        futures = [pool.submit(one, job, path) for job, path in pending]
                        for fut in futures:
                            try:
                                fut.result()
                            except _Stopped:
                                pass
                            except Exception as e:  # noqa: BLE001 - 一张失败不影响别的，最后一起报
                                errors.append(e)
        except Exception as e:  # noqa: BLE001
            errors.append(e)
        task.speed, task.eta = 0, None
        if task._stop:
            if self._stopped(task):
                task.files.cleanup()
                if task._expected_name and task._expected_name == getattr(task, "_new_gallery_dir", None):
                    try:
                        os.rmdir(task._expected_name)
                    except OSError:
                        pass
            return
        if errors:
            msg, raw = core.friendly_error(errors[0], task.video.url)
            hint = f'{len(errors)} 个文件下载失败：{msg}（点重试会接着下没下好的）' if got['done'] else msg
            self._fail_task(task, error=hint, error_raw=raw)
            return
        task.outputs = [outputs[k] for k in sorted(outputs) if outputs[k]]
        task.filepath = task._expected_name
        if len(jobs) == 1:      # 只有一个文件：扩展名可能按真实格式改过
            task.filepath = (created[0] if created else core.existing_variant(task.filepath, video=jobs[0][4])) \
                or task.filepath
        task.progress, task.stage = 1.0, ''
        task.downloaded = task.total = got['bytes']
        self._transition(task, core.DONE if got['new'] or not got['done'] else core.EXISTS)
        self.log('info', f'[任务{task.id}] 图文已保存 {len(jobs)} 个文件 → {task.filepath}')

    def _reparse(self, task, old, logger):
        """直链过期：用原网址重新解析，换上新的下载地址。标题、作者、ID 这些沿用原来的（见 _IDENTITY_KEYS）：
        文件名不变，才能接着已经下了一半的 .part 下。新地址也给字幕、弹幕、封面用。"""
        y = core.yt()
        url = old['webpage_url']
        settings = self.get_settings()
        # 解析器可能卡在站点响应里。暂停后立即继续会清掉 task._stop，旧解析仍必须失效。
        retired = threading.Event()

        def stopped():
            return retired.is_set() or bool(task._stop)

        def again(text):
            with self._lock:
                if stopped():
                    return False
                task.retry = text
            self.on_update(task)
            return not stopped()

        def extract():
            if stopped():
                raise fastdl.Cancelled()
            core.ensure_js_runtime(url, settings, None, self.log)
            # 不能沿用下载器的 on_retry，迟到的提示会改动下一次尝试的进度。
            opts = core.base_options(settings, core._Logger(self.log, getattr(logger, 'prefix', '')))
            opts.update(writesubtitles=True, vd_reparse_stop=stopped)
            if stopped():
                raise fastdl.Cancelled()
            return core.extract(opts, url, log=self.log, again=again)

        try:
            result = fastdl.cancellable(extract, stopped)
        finally:
            retired.set()
        if task._stop:
            raise fastdl.Cancelled()
        new = y.YoutubeDL.sanitize_info(result, True)
        if new.get('_type') == 'playlist' or not (new.get('formats') or new.get('url')):
            raise y.DownloadError(f'重新解析 {url} 没有拿到下载地址')
        expected = old.get('vd_source_id') or old.get('id')
        douyin = old.get('extractor_key') == 'DouyinShare'
        if (task.refresh_source or douyin) and expected is not None and str(new.get('id')) != str(expected):
            raise y.DownloadError('重新解析得到的作品与原任务不同，已保留旧文件，请重新选择')
        if douyin:
            def streams(info):
                return {f.get('format_id'): tuple(f.get(k) for k in ('width', 'height', 'vcodec', 'acodec', 'filesize'))
                        for f in info.get('formats') or []}
            before, after = streams(old), streams(new)
            # 2.9.0 存下的失败任务没有画质记录（before 里查不到这一档）：只核对作品和格式编号，不然永远重试不了。
            # 有记录的照旧逐项比对。
            if new.get('extractor_key') != 'DouyinShare' or any(
                    fid not in after or (fid in before and after[fid] != before[fid]) for fid, _ in task.option.streams):
                raise y.DownloadError('这次没拿到原来的抖音画质，已保留进度，请稍后重试')
        new['vd_source_id'] = new.get('id')  # 文件名仍用原 ID，续传核对这次真正解析出的 ID
        new.update({k: old[k] for k in _IDENTITY_KEYS if k in old})
        with self._lock:
            if task._stop:
                raise fastdl.Cancelled()
            task.video.info = new
        return new

    @staticmethod
    def _wait(task, seconds):
        """等几秒（随时可以暂停 / 取消）。返回 True 表示等的时候被暂停或取消了"""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if task._stop:
                return True
            time.sleep(0.2)
        return bool(task._stop)

    def _finish(self, task, exists=False):
        task.progress, task.speed, task.eta, task.stage = 1.0, 0, None, ''
        size = _file_size(task.filepath)
        if size:
            # 显示实际的文件大小：清晰度选项里的大小只是预估，片段任务的预估更是整个视频的
            task.downloaded = task.total = size
        primary = task.burned_path if task.burned_path and os.path.isfile(task.burned_path) else task.filepath
        task.outputs = [f for path, kind in [(primary, task.option.kind), *task.attachments.items()]
                        if (f := task.files.output(path, kind))]
        self._transition(task, core.EXISTS if exists else core.DONE)

    _EXTRA_IDLE = 30

    def _download_extras(self, task, logger):
        """字幕和弹幕单独下载：失败只记警告，不影响已经下好的视频。"""
        from ..task_files import signature
        s = self.get_settings()
        info = task.video.info
        if task.option.kind == 'image' or not task.filepath:
            return
        human, autos = core.pick_subtitles(info, s.sub_langs) if s.save_subs and task.save_subs and not task.section \
            else ([], [])
        want_dm = s.save_danmaku and task.save_danmaku and core.has_danmaku(info)
        if not (human or autos or want_dm):
            return
        if not self._network_again(task):
            raise core.yt().DownloadCancelled()
        self._transition(task, core.MERGING, stage='下载字幕/弹幕')
        self.on_update(task)
        base = os.path.splitext(task.filepath)[0]
        if task.recovery:
            # 等下载位时目录可能变化。拿到名额后先按语言跳过有冲突的附件。
            def available(lang):
                try:
                    for path in glob.glob(glob.escape(f'{base}.{lang}.') + '*'):
                        task.files.check(path)
                    return True
                except OSError:
                    self.log('warning', f'[任务{task.id}] 附件位置已被占用，跳过这项附件')
                    return False
            human = [lang for lang in human if available(lang)]
            autos = [lang for lang in autos if available(lang)]
            want_dm = want_dm and available('danmaku')
            if not (human or autos or want_dm):
                return
        last_data = time.monotonic()
        partials = {}
        langs = human + autos + (['danmaku'] if want_dm else [])
        stems = {f'{base}.{lang}' for lang in langs}

        def stop():
            return bool(task._stop) or time.monotonic() - last_data >= self._EXTRA_IDLE

        def progress(d):
            nonlocal last_data
            last_data = time.monotonic()
            if not task.recovery:
                return
            path = d.get('tmpfilename')
            if path and path.endswith('.part') and (stamp := signature(path)):
                # 下载器在写入回调之后才刷新缓冲、关文件。只记首次所见的身份和最后写到的长度。
                identity, _ = partials.get(path, (stamp[:2], None))
                partials[path] = (identity, d.get('downloaded_bytes'))
            # 后一条字幕超时可能拿不到整个结果。保留已经从本次 .part 改名的成品。
            if (d.get('status') == 'finished' and (path := d.get('filename'))
                    and os.path.splitext(path)[0] in stems):
                identity, size = partials.get(path + '.part', (None, None))
                if (stamp := signature(path)) and stamp[:2] == identity and stamp[2] == size:
                    task.files.finished(path, changed=True)
                    task.attachments[path] = 'subtitle'

        opts = core.base_options(s, logger)
        opts.update({
            'vd_cancel_http': stop, 'socket_timeout': 10, 'retries': 1, 'fragment_retries': 1,
            'progress_hooks': [progress],
            'skip_download': True, 'writesubtitles': True, 'writeautomaticsub': bool(autos),
            'subtitleslangs': langs,
            'subtitlesformat': 'srt/best', 'ignoreerrors': True, 'overwrites': True,
            'format': task.option.format,
            'outtmpl': {'default': base.replace('%', '%%') + '.%(ext)s'},
        })
        source = None
        try:
            with core.new_ydl(opts) as ydl:
                if task.recovery:
                    # 拼清单或下载前一条字幕也可能耗时。yt-dlp 每条写入前会在这里删除已有文件。
                    existing = ydl.existing_file

                    def checked_existing(filepaths, **kwargs):
                        task.files.check(task.filepath)
                        paths = tuple(filepaths)
                        for path in set(paths):
                            if path and os.path.splitext(path)[0] in stems:
                                for candidate in (path, path + '.part'):
                                    if os.path.lexists(candidate):
                                        task.files.check(candidate)
                        return existing(paths, **kwargs)
                    ydl.existing_file = checked_existing
                source = core.fix_hls_subs(ydl, info, human, task.option)
                result = ydl.process_ie_result(copy.deepcopy(source), download=True) or {}
                for item in [result, *(result.get('requested_downloads') or [])]:
                    for lang, sub in (item.get('requested_subtitles') or {}).items():
                        if sub.get('filepath') and lang in opts['subtitleslangs']:
                            task.files.finished(sub['filepath'], changed=sub['filepath'] not in task.attachments)
                            task.attachments[sub['filepath']] = 'subtitle'
        except Exception as e:  # noqa: BLE001
            if not task._stop:
                reason = '等待超时' if stop() else str(e)
                self.log('warning', f'[任务{task.id}] 字幕/弹幕下载失败：{reason}')
        for path, (identity, size) in partials.items():
            if (stamp := signature(path)) and stamp[:2] == identity and stamp[2] == size:
                task.files.finished(path, changed=True)
        self._claim_inline_subs(task, source, base, langs)
        if task._stop:
            raise core.yt().DownloadCancelled()
        got = [lang for lang in human + autos
               if any(p.startswith(f'{base}.{lang}.') for p in task.attachments)]
        if got:
            self.log('info', f'[任务{task.id}] 已保存字幕：' + '、'.join(core.sub_name(lang, lang in autos) for lang in got))
        xml = base + '.danmaku.xml'
        if want_dm and os.path.exists(xml):
            fmt = next((f for f in info.get('formats') or [] if f.get('format_id') == task.option.streams[0][0]),
                       info) if task.option.streams else info
            try:
                task.files.check(xml)
                if task.recovery and os.path.lexists(base + '.danmaku.ass'):
                    task.files.check(base + '.danmaku.ass')
                n = danmaku.convert_file(xml, base + '.danmaku.ass', fmt.get('width'), fmt.get('height'),
                                         section=task.section, area=s.danmaku_area)
                task.files.finished(base + '.danmaku.ass', changed=True)
                task.attachments[base + '.danmaku.ass'] = 'danmaku'
                task.files.make_data_dir(os.path.join(os.path.dirname(base), self.DANMAKU_DIR))
                task.danmaku_xml = self._stash_danmaku_xml(xml, base, task.section)
                task.files.finished(task.danmaku_xml, changed=True)
                self.log('info', f'[任务{task.id}] 已保存弹幕 {n} 条 → {os.path.basename(base)}.danmaku.ass')
            except Exception as e:  # noqa: BLE001
                self.log('warning', f'[任务{task.id}] 弹幕转换失败（保留原始 XML）：{e}')
        if task.recovery:
            self._checkpoint(task, 'burn', subs=got, autos=autos)
        self._finish_extras(task, got, autos)

    @staticmethod
    def _claim_inline_subs(task, info, base, langs):
        """正文就在解析结果里的字幕（B 站 CC/AI 字幕、自己拼好的 HLS 字幕）由 yt-dlp 直接写文件，不经过下载器，
        没有进度回调。后面的附件被暂停、取消或超时打断时拿不到最终结果，这里按内容认领：
        文件和这条字幕的正文一字不差，才算本任务写的。同名但内容不同的文件是别人放的，不登记、不交付、不删除。"""
        from ..task_files import signature
        info = info or {}
        for lang in langs:
            tracks = []
            for kind in ('subtitles', 'automatic_captions'):
                found = (info.get(kind) or {}).get(lang)
                tracks += found if isinstance(found, list) else []
            for sub in tracks:
                data, ext = (sub.get('data'), sub.get('ext')) if isinstance(sub, dict) else (None, None)
                path = f'{base}.{lang}.{ext}'
                if not isinstance(data, str) or not isinstance(ext, str) or path in task.attachments:
                    continue
                try:
                    raw = data.encode('utf-8')
                    stamp = signature(path)
                    if not stamp or stamp[2] != len(raw):
                        continue
                    with open(path, 'rb') as f:
                        if f.read(len(raw) + 1) != raw:
                            continue
                    if signature(path) != stamp:
                        continue
                    task.files.finished(path, changed=True)
                except (OSError, ValueError):
                    continue
                task.attachments[path] = 'subtitle'

    def _finish_extras(self, task, got, autos):
        # 弹幕和字幕已下载，暂停后只恢复本地处理，不重取或覆盖已保存的附件。
        s = self.get_settings()
        if task.recovery.get('step') != 'embed':
            base = os.path.splitext(task.filepath)[0]
            ass = base + '.danmaku.ass'
            if not (s.save_danmaku and task.save_danmaku):
                task.attachments.pop(ass, None)
                task.danmaku_xml = ''
            task.extras = got + (['danmaku'] if ass in task.attachments else [])
            if 'danmaku' in task.extras and s.burn_danmaku and task.option.kind == 'video':
                self._burn_danmaku(task, base, s)
            if task.recovery:
                self._checkpoint(task, 'embed', subs=got, autos=autos)
        if got and s.embed_subs and task.option.kind == 'video':
            self._embed_subs(task, got, autos)
        task.stage = ''

    # MKV 不嵌：它的封面是附件，重新封装后会变成一条普通的画面轨道（合并出来的都是 MP4，MKV 只有个别网站直接给）
    _SUB_CODEC = {'.mp4': 'mov_text', '.m4v': 'mov_text', '.mov': 'mov_text', '.webm': 'webvtt'}
    # 播放器认的是三个字母的语言代码
    _LANG3 = {'zh': 'chi', 'ai-zh': 'chi', 'en': 'eng', 'ja': 'jpn', 'ko': 'kor', 'fr': 'fre', 'de': 'ger', 'es': 'spa', 'ru': 'rus',
              'pt': 'por', 'it': 'ita', 'ar': 'ara', 'th': 'tha', 'vi': 'vie', 'id': 'ind'}

    def _embed_subs(self, task, langs, autos):
        """把下载好的字幕放进视频文件（不重新编码），放好后删掉单独的字幕文件；失败时字幕文件原样留着。
        第一条（中文优先，见 pick_subtitles）设为默认，播放器打开就显示。"""
        from ..proc_job import run_ffmpeg
        ff = os.path.join(ffmpeg_dir() or '', 'ffmpeg.exe')
        videos = [p for p in dict.fromkeys((task.filepath, task.burned_path)) if p and os.path.isfile(p)]
        bases = [os.path.splitext(p)[0] for p in videos]
        files = []                      # 字幕文件和其中一个视频同名（只留弹幕版时已经改成和弹幕版同名）
        for lang in langs:
            hit = next((p for b in bases for p in glob.glob(glob.escape(f'{b}.{lang}.') + '*')), None)
            if hit:
                files.append((lang, hit))
        videos = [p for p in videos if os.path.splitext(p)[1].lower() in self._SUB_CODEC]
        if not files or not videos or not os.path.isfile(ff):
            return
        task.stage = '把字幕放进视频'
        self.on_update(task)
        try:
            for path in videos:
                task.files.check(path)
                ext = os.path.splitext(path)[1]
                tmp = os.path.join(os.path.dirname(path), f'{uuid.uuid4().hex}.temp{ext}')
                cmd = [ff, '-hide_banner', '-v', 'error', '-y', '-i', path]
                for _, f in files:
                    task.files.check(f)
                    cmd += ['-i', f]
                cmd += ['-map', '0:v', '-map', '0:a?']      # 视频（连同嵌在里面的封面）和声音；以前放过的字幕不要，免得重复
                for i in range(len(files)):
                    cmd += ['-map', str(i + 1)]
                cmd += ['-c', 'copy', '-c:s', self._SUB_CODEC[ext.lower()]]
                for i, (lang, _) in enumerate(files):
                    base = core._lang_key(lang[:-5] if lang.endswith('-orig') else lang)
                    name = core.sub_name(lang, lang in autos)
                    code = self._LANG3.get(base) or self._LANG3.get(base.split('-')[0]) or 'und'
                    cmd += [f'-metadata:s:s:{i}', f'language={code}', f'-metadata:s:s:{i}', f'title={name}',
                            f'-metadata:s:s:{i}', f'handler_name={name}', f'-disposition:s:{i}', '0' if i else 'default']
                try:
                    run_ffmpeg([*cmd, '-strict', 'unofficial', '-movflags', '+faststart', tmp], should_stop=lambda: bool(task._stop))
                    task.files.check(path)
                    os.replace(tmp, path)
                    task.files.finished(path, changed=True)
                finally:
                    if os.path.exists(tmp):
                        os.remove(tmp)
        except InterruptedError:
            raise core.yt().DownloadCancelled() from None
        except Exception as e:  # noqa: BLE001 - 放不进去就留着单独的字幕文件
            self.log('warning', f'[任务{task.id}] 字幕没能放进视频，保留单独的字幕文件：{e}')
            return
        for _, f in files:
            try:
                task.files.check(f)
                os.remove(f)
            except OSError:
                pass
        task.subs_embedded = True
        self.log('info', f'[任务{task.id}] 字幕已放进视频文件：{"、".join(core.sub_name(x, x in autos) for x, _ in files)}')

    @staticmethod
    def _publish_audio(source, target):
        # 同名重试也只创建新文件。Windows 的 rename 不会覆盖，其他系统用硬链接原子占名。
        base = os.path.splitext(target)[0]
        for i in range(1, 10001):
            path = target if i == 1 else f'{base} ({i}).m4a'
            try:
                (os.rename if os.name == 'nt' else os.link)(source, path)
                return path
            except FileExistsError:
                continue
        raise OSError('同名音频太多，请更换下载目录')

    def _extract_audio(self, task, source):
        from ..ffmpeg_runner import run_ffmpeg
        if not task.files.output(source, 'video', existing=True):
            raise RuntimeError('临时视频已变化，请重新下载')
        self._transition(task, core.MERGING, stage='提取音轨', speed=0, eta=None)
        self.on_update(task)
        if task._stop:
            raise InterruptedError()
        temp = task.files.temp(task._expected_name)
        try:
            # 不允许自动转码。过滤器同时拒绝实际为 MP3 等非 AAC 的音轨。
            run_ffmpeg([os.path.join(ffmpeg_dir() or '', 'ffmpeg.exe'), '-v', 'error', '-n', '-xerror',
                        '-abort_on', 'empty_output', '-i', source, '-map', '0:a:0', '-vn', '-c:a', 'copy',
                        '-bsf:a', 'aac_adtstoasc', temp], should_stop=lambda: bool(task._stop))
        except RuntimeError as e:
            if 'matches no streams' in str(e):
                raise RuntimeError('这个视频没有音轨') from None
            raise RuntimeError('提取失败，请检查视频是否完整、音轨是否为 AAC 和可用空间') from None
        finally:
            task.files.remember(temp)
        if task._stop:
            raise InterruptedError()
        return self._publish_audio(temp, task._expected_name)

    def _make_gif(self, task):
        """X 的动图：把下载下来的 MP4 转成 GIF，转好后删掉 MP4（想要 MP4 的可以选「MP4 视频」）"""
        from .. import gif
        src = task.filepath
        out = os.path.splitext(src)[0] + '.gif'
        self._transition(task, core.MERGING, stage='转成 GIF')
        task.speed, task.eta = 0, None
        self.on_update(task)
        t0 = time.monotonic()
        try:
            task.files.check(src)
            original = task.files.check(out) if os.path.lexists(out) else None
            w, h, size, task.note = gif.make(os.path.join(ffmpeg_dir() or '', 'ffmpeg.exe'), src, out, task.option.limit,
                                             should_stop=lambda: bool(task._stop), original=original)
        except InterruptedError:
            if task._stop == 'cancel':
                task.files.check(src)
                os.remove(src)
            raise core.yt().DownloadCancelled() from None
        self.log('info', f'[任务{task.id}] 已转成 GIF：{w}×{h}，{core.fmt_size(size)}，用时 {time.monotonic() - t0:.1f} 秒')
        task.filepath = out
        task.files.finished(out, changed=True)
        try:
            task.files.check(src)
            os.remove(src)
        except OSError as e:
            self.log('warning', f'[任务{task.id}] 没删掉转换前的 MP4：{e}')
        task.stage = ''

    def _burn_danmaku(self, task, base, s):
        """生成「弹幕版」：弹幕画进视频并升到 60/120 帧，VLC 等任何播放器里都和网页版一样顺滑。"""
        out = f'{base}{core.BURNED_MARK}.mp4'
        original = task.files.check(out) if os.path.lexists(out) else None
        if original and not task.overwrite and os.path.getmtime(out) >= os.path.getmtime(task.filepath):
            task.files.check(out)
            task.burned_path = out
            task.extras.append('burned')
            return
        ff = os.path.join(ffmpeg_dir() or '', 'ffmpeg.exe')
        if not os.path.isfile(ff):
            return
        fps = s.danmaku_fps if s.danmaku_fps in (60, 120) else 60
        if fps > 60 and s.danmaku_4k_60:
            # 4K 120 帧：软件编码非常慢，而且生成的是 H.264 Level 6，很多手机、电视的硬件解码器放不了
            fmt = next((f for f in task.video.info.get('formats') or []
                        if task.option.streams and f.get('format_id') == task.option.streams[0][0]), task.video.info)
            if min(fmt.get('width') or 0, fmt.get('height') or 0) >= 2160:
                fps = 60
                self.log('info', f'[任务{task.id}] 4K 视频的弹幕版按 60 帧生成：4K 120 帧编码非常慢，生成的文件很多手机、电视也放不了'
                                 '（想要 120 帧可以在 设置 → 字幕与弹幕 里关掉「4K 视频的弹幕版最高 60 帧」）')
        task.stage = f'弹幕版{fps}帧'
        self.on_update(task)
        last = [0.0]

        def progress(p):
            now = time.monotonic()
            if now - last[0] >= 0.3:
                last[0] = now
                task.stage = f'弹幕版{fps}帧 {p * 100:.0f}%'
                self.on_update(task)
        t0 = time.monotonic()
        try:
            dur = (task.section[1] - task.section[0]) if task.section else task.video.info.get('duration')
            task.files.check(task.filepath)
            task.files.check(base + '.danmaku.ass')
            danmaku.burn(ff, task.filepath, base + '.danmaku.ass', out, fps=fps,
                         duration=dur, on_progress=progress,
                         should_stop=lambda: bool(task._stop), original=original)
            task.burned_path = out
            task.files.finished(out, changed=True)
            task.extras.append('burned')
            self.log('info', f'[任务{task.id}] 已生成弹幕版（{fps}帧，用时 {time.monotonic() - t0:.0f} 秒）→ '
                             f'{os.path.basename(out)}')
            if not s.keep_original:
                self._keep_only_burned(task, base, out)
        except InterruptedError:
            raise core.yt().DownloadCancelled()
        except Exception as e:  # noqa: BLE001 - 弹幕版失败不影响原视频
            self.log('warning', f'[任务{task.id}] 生成弹幕版失败：{e}')

    DANMAKU_DIR = '弹幕数据'

    @classmethod
    def _stash_danmaku_xml(cls, xml, base, section=None):
        """原始弹幕数据单独存到视频旁边的「弹幕数据」文件夹（文件名与视频相同），留给以后的播放器做弹幕开关。
        片段任务只保留片段时间内的弹幕，并把时间平移到从 0 开始，和片段视频对齐。"""
        folder = os.path.join(os.path.dirname(base), cls.DANMAKU_DIR)
        os.makedirs(folder, exist_ok=True)
        target = os.path.join(folder, os.path.basename(base) + '.xml')
        if section:
            danmaku.write_xml_section(xml, target, section)
            os.remove(xml)
        else:
            os.replace(xml, target)
        return target

    def _keep_only_burned(self, task, base, out):
        """只保留弹幕版：删掉原视频和外挂弹幕，字幕改名配给弹幕版（播放器才会自动加载）。"""
        new_base = os.path.splitext(out)[0]
        from ..task_files import _move_new
        ass = base + '.danmaku.ass'
        for path in [task.filepath] + ([ass] if task.attachments.get(ass) == 'danmaku' else []):
            try:
                task.files.check(path)
                os.remove(path)
            except OSError:
                pass
        for sub, kind in list(task.attachments.items()):
            if kind != 'subtitle' or not sub.startswith(base + '.') or not sub.endswith(('.srt', '.vtt')):
                continue
            try:
                task.files.check(sub)
                renamed = new_base + sub[len(base):]
                _move_new(sub, renamed)
                task.files.finished(renamed, changed=True)
                task.attachments[renamed] = task.attachments.pop(sub)
            except OSError:
                pass
        if task.danmaku_xml and os.path.exists(task.danmaku_xml):
            # 弹幕数据跟着改名，和弹幕版视频同名
            new_xml = os.path.join(os.path.dirname(task.danmaku_xml), os.path.basename(new_base) + '.xml')
            try:
                task.files.check(task.danmaku_xml)
                _move_new(task.danmaku_xml, new_xml)
                task.files.finished(new_xml, changed=True)
                task.danmaku_xml = new_xml
            except OSError:
                pass
        task.filepath = out
        self.log('info', f'[任务{task.id}] 已删除原视频，只保留弹幕版（原始弹幕数据在「{self.DANMAKU_DIR}」文件夹）')

    def _stalled(self, task):
        """一点数据都没有了，正在重新连接：在卡片上说一声，不然像是软件卡住了。来了数据 _on_progress 会去掉"""
        task.retry, task.speed, task.eta = '网络没有反应，正在重新连接', 0, None
        self.on_update(task)

    def _on_progress(self, task, d):
        if task._stop and task._stop != 'finish':
            raise core.yt().DownloadCancelled()
        status = d.get('status')
        fid = (d.get('info_dict') or {}).get('format_id') or '?'
        if status == 'downloading':
            if task.status == core.MERGING:      # 下载前的封面转换等结束后回到「下载中」
                self._transition(task, core.RUNNING, stage='')
            done = d.get('downloaded_bytes') or 0
            total = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
            if done > task._stream_progress.get(fid, (0, 0))[0]:
                task._last_data, task.retry = time.monotonic(), ''
            task._stream_progress[fid] = (done, total)
            task.speed = d.get('speed') or 0
            task.eta = d.get('eta')
            if task.live:
                task.recorded = d.get('vd_seconds') or task.recorded
        elif status == 'finished':
            total = d.get('total_bytes') or d.get('downloaded_bytes') or 0
            task._stream_progress[fid] = (total, total)
        else:
            return
        if task.live:
            task._expected_name = d.get('filename') or task._expected_name      # 实际写的是 .ts，和解析时算的名字不一样
        self._recalc(task)
        now = time.monotonic()
        if status == 'finished' or now - getattr(task, '_last_emit', 0) >= 0.25:
            task._last_emit = now
            self.on_update(task)

    @staticmethod
    def _recalc(task):
        streams = task.option.streams or [('?', 0)]
        prog = task._stream_progress
        # 片段任务：清晰度选项里的预估大小是整个视频的，按片段的长短折算
        scale = task.estimated_size() / task.option.size if task.section and task.option.size else 1
        pairs = [(prog.get(fid, (0, 0))[0], prog.get(fid, (0, 0))[1] or int(est * scale)) for fid, est in streams]
        together = bool(prog) and not any(fid in prog for fid, _ in streams)
        if together:
            # 进度里的格式编号和清晰度选项里的对不上：片段下载时 ffmpeg 一次下完音视频（编号是「视频+音频」），
            # 或者只有一路、编号写法不同。直接用进度里报的
            pairs = list(prog.values())
        done_sum = sum(d for d, _ in pairs)
        total_sum = sum(t for _, t in pairs)
        if all(t for _, t in pairs):
            now = min(done_sum / total_sum, 1.0)
        else:
            now = sum(min(d / t, 1.0) if t else 0 for d, t in pairs) / len(pairs)
        # HLS / DASH 的总大小是边下边估的，算出来的百分比会来回跳：数据没变少就不往回退（从头重下时数据会变少，照实写）
        task.progress = max(now, task.progress) if done_sum >= task.downloaded else now
        task.downloaded, task.total = done_sum, total_sum
        if len(streams) > 1 and not together:
            idx = max(1, sum(1 for fid, _ in streams if fid in task._stream_progress))
            task.stage = f'{"视频" if idx == 1 else "音频"} {idx}/{len(streams)}'
        elif not task.live:
            task.stage = ''

    # 后处理器名字是 yt-dlp 的 pp_key()（类名去掉 FFmpeg 前缀和 PP 后缀）
    _PP_NAMES = {'Merger': '合并音视频', 'ExtractAudio': '转换音频', 'FixupM3u8': '修复封装',
                 'FixupDuplicateMoov': '修复封装', 'FixupStretched': '修复封装', 'FixupTimestamp': '修复封装',
                 'VideoConvertor': '转换格式', 'VideoRemuxer': '转换格式', 'EmbedThumbnail': '写入封面'}
    # 下载开始前就会跑、而且很快的后处理器：只显示阶段，不改状态
    _PRE_DL_PPS = {'ThumbnailsConvertor', 'MoveFiles'}

    def _on_postprocess(self, task, d):
        pp = d.get('postprocessor') or ''
        if pp in self._PRE_DL_PPS:
            return
        if d.get('status') == 'started':
            task.post, task.post_eta, task._post = None, None, (ffprog.Eta(), None)
            self._transition(task, core.MERGING, stage=self._PP_NAMES.get(pp, '处理中'), speed=0, eta=None)
            if pp == 'Merger':
                self._local_merge(task)
            self.on_update(task)
        elif d.get('status') == 'finished':
            with self._lock:
                task.post, task.post_eta, task._post = None, None, None       # 后面的弹幕版、放字幕有自己的进度
            path = (d.get('info_dict') or {}).get('filepath')
            if path:
                task.filepath = path

    def _on_post_progress(self, task, d):
        """ffmpeg 正在合并、转换（ffprog.py 的线程每 0.3 秒报一次）→ 卡片上的百分比和「还要约几秒」。数字变了才动界面"""
        if task.status != core.MERGING or task._post is None:
            return
        meter, shown = task._post
        a, b = task.section or (0, 0)
        seconds = (b - a) if task.section else task.video.info.get('duration')
        f = ffprog.fraction(d['steps'], seconds, d['size'] if d['pp'] in ffprog.COPY else 0)
        left = meter.update(f * (1 - ffprog.TAIL if d['tail'] else 1))
        now = (int(meter.fraction * 100), left)
        if now != shown and meter.fraction > 0:
            with self._lock:
                if task._post is None or task._post[0] is not meter:      # 这一步刚好做完了：别把旧数字写回去
                    return
                task._post = (meter, now)
                task.post, task.post_eta = meter.fraction, left
            self.on_update(task)

    @staticmethod
    def _cleanup_partial(task):
        task.files.cleanup()
        task.recovery = {}

    def _drop_old_partials(self, task, old_name):
        if old_name and old_name != task._expected_name:
            task.files.cleanup(old_name)

    def running_count(self):
        return sum(1 for t in self.tasks if t.status in (core.RUNNING, core.MERGING))
