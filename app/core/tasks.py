"""下载任务与状态。保留原构造顺序、按对象区分任务的语义和不展开私有内容的显示方式。"""
import threading
import time
import uuid
from dataclasses import dataclass
from .. import clip, fragfix
from .parser import ParsedVideo
from .quality import QualityOption
from ..task_files import TaskFiles


QUEUED, RUNNING, MERGING, PAUSED, DONE, EXISTS, FAILED, CANCELED = (
    'queued', 'running', 'merging', 'paused', 'done', 'exists', 'failed', 'canceled')
STATUS_TEXT = {QUEUED: '等待中', RUNNING: '下载中', MERGING: '处理中', PAUSED: '已暂停', DONE: '已完成',
               EXISTS: '已存在', FAILED: '失败', CANCELED: '已取消'}


def _now_name():
    return time.strftime('%Y-%m-%d %H_%M_%S')


@dataclass(eq=False, repr=False, init=False)
class DownloadTask:
    _next_id = 1

    video: ParsedVideo
    option: QualityOption
    out_dir: str
    save_cover: bool
    id: int
    status: str
    progress: float
    speed: float
    eta: float | None
    downloaded: int
    total: int
    filepath: str
    error: str
    error_raw: str
    stage: str
    post: float | None  # 合并、转换干到哪了（0 到 1），还不知道是 None。见 ffprog.py
    post_eta: int | None  # 大约还要几秒
    _post: tuple | None
    recovery: dict
    refresh_source: bool
    _stop: str | None  # None / 'pause' / 'cancel' / 'finish'（录直播时点了「结束录制」，录到的要存好）
    _stream_progress: dict
    _expected_name: str
    pick: tuple | None  # 图文：只下其中几张（第几张，从 1 起，排好序的元组）；None = 全部
    overwrite: bool  # 用户确认「重新下载」时覆盖已有文件
    save_subs: bool
    save_danmaku: bool
    extras: list
    subs_embedded: bool  # 字幕已经放进视频文件里了
    burned_path: str
    danmaku_xml: str
    section: tuple | None  # (开始秒, 结束秒)：只下载这一段
    precise: bool  # 精确剪切（切点附近重新编码）
    retry: str  # 一直没收到数据、正在重试时的说明（「服务器没响应，正在重试（3/10）」）
    hint: str  # 第一次下到弹幕版（burned）、字幕（subs）：界面在任务下面说明一下（gui.TaskHint）
    note: str  # 下完后要告诉用户的话（「服务器上缺了 2 片视频（约 4 秒），已跳过」）
    _frag: fragfix.FragState  # 分片下载（HLS / DASH）里哪几片下不下来、跳过了哪几片
    _last_data: float  # 上次收到数据的时间
    recorded: float  # 直播：录了多少秒
    ended: bool  # 直播：用户点了「结束录制」（不是对方下播、断网）
    began: str  # 直播：什么时候开始录的（写进文件名）
    files: TaskFiles
    _settled: threading.Event
    outputs: list | None
    attachments: dict
    cloud: bool
    cloud_group: str
    cloud_account: str
    # 只在实际开始下载、创建图文目录或第一次报告进度时写入。
    _slot: bool
    _new_gallery_dir: str
    _last_emit: float
    _slim_info: tuple[dict, dict]  # 保存或恢复任务时才缓存原始信息和精简副本

    def __init__(self, video: ParsedVideo, option: QualityOption, out_dir, save_cover=False):
        self.id = DownloadTask._next_id
        self.cloud_group = f'task:{self.id}:{uuid.uuid4().hex}'
        DownloadTask._next_id += 1
        self.video = video
        self.option = option
        self.out_dir = out_dir
        self.status = QUEUED
        self.progress = 0.0
        self.speed = 0
        self.eta = None
        self.downloaded = 0
        self.total = option.size
        self.filepath = ''
        self.error = ''
        self.error_raw = ''
        self.stage = ''
        self.post = None            # 合并、转换干到哪了（0 到 1）；还不知道是 None。见 ffprog.py
        self.post_eta = None        # 大约还要几秒
        self._post = None
        self.recovery = {}
        self.refresh_source = False
        self._stop = None
        self._stream_progress = {}
        self._expected_name = ''
        self.save_cover = save_cover and bool(video.info.get('thumbnail'))
        self.pick = None
        self.overwrite = False
        self.save_subs = True
        self.save_danmaku = True
        self.extras = []
        self.subs_embedded = False
        self.burned_path = ''
        self.danmaku_xml = ''
        self.section = None
        self.precise = False
        self.retry = ''
        self.hint = ''
        self.note = ''
        self._frag = fragfix.FragState()
        self._last_data = 0.0
        self.recorded = 0.0
        self.ended = False
        self.began = ''
        self.files = TaskFiles(out_dir)
        self._settled = threading.Event()
        self._settled.set()
        self.outputs = None
        self.attachments = {}
        self.cloud = False
        self.cloud_account = ''

    @property
    def live(self):
        """正在直播的：没有总大小，一直录到点「结束录制」或者下播；不能暂停了再接着录"""
        return bool(self.video.info.get('is_live'))

    @property
    def tag(self):
        """清晰度标签；片段任务带上起止时间（写进文件名、历史记录）。精确剪切的也写明：同一段已经有快速剪的，
        再下一份精确的是另一个文件，名字一样的话会被当成「已存在」，同时下还会互相覆盖"""
        if not self.section:
            return self.option.tag
        return f'{self.option.tag}] [片段 {clip.label(self.section)}' + (' 精确' if self.precise else '')

    @property
    def active(self):
        return self.status in (QUEUED, RUNNING, MERGING)

    def estimated_size(self):
        """预估大小。清晰度选项里的大小是整个视频的：片段任务按片段占整个视频的比例折算"""
        size = self.option.size or 0
        dur = self.video.duration or self.video.info.get('duration') or 0
        if self.section and dur and size:
            a, b = self.section
            size = int(size * max(0.0, min(1.0, (b - a) / dur)))
        return size
