"""解析结果卡片、行状态与弹幕提示。"""
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QVBoxLayout
from . import core
from .ui import Card, Spark
from .widgets import cover_url


def will_burn(s, info, option):
    """按现在的设置，这个选项下完以后会不会生成弹幕版"""
    return bool(s.save_danmaku and s.burn_danmaku and option.kind == 'video' and core.has_danmaku(info))


def danmaku_tag(s):
    """解析卡片上「弹幕」标签的字、鼠标放上去的说明。有用户以为只能下弹幕版（#32）：写明会下成什么、在哪改。"""
    if not s.save_danmaku:
        return '有弹幕', '现在下到的是没有弹幕的原视频。想要弹幕：点亮输入框下面的「弹幕」'
    if not s.burn_danmaku:
        return '弹幕', ('下到的是原视频，另外存一份 .danmaku.ass 弹幕文件：PotPlayer、VLC 打开视频时自动显示，可以在播放器里关。\n'
                      '不要弹幕：点一下输入框下面的「弹幕」关掉')
    return '弹幕版', ('会下成弹幕版：弹幕画进视频里，' + ('原视频也会留下。' if s.keep_original else '不另外留原视频。') +
                   '\n不要弹幕：点一下输入框下面的「弹幕」关掉')


def danmaku_chip_tip(s):
    on = ('另外存一份 .danmaku.ass 弹幕文件，PotPlayer、VLC 打开视频时自动显示' if not s.burn_danmaku else
          '下成弹幕版（弹幕画进视频里），原视频也留下' if s.keep_original else '下成弹幕版（弹幕画进视频里），不另外留原视频')
    return f'B站视频的弹幕\n打开：{on}\n关闭：只要原视频，没有弹幕'


class ResultRow:
    def __init__(self, token, url):
        self.token = token
        self.url = url
        self.state = 'parsing'
        self.video = None
        self.error = ''
        self.error_raw = ''
        self.card = None
        self.combo = None
        self.cover = None
        self.badge = None
        self.dm_tag = None           # 「弹幕版」标签：改了设置要跟着变
        self.dl_btn = None
        self.spark = None
        self.status_text = ''        # 解析前的准备工作（如「正在准备 YouTube 组件」）
        self.status_label = None
        self.outdated = False        # 报错像是解析内核过期了
        self.why = None              # 为什么没解析成功、怎么办（explain.Why）
        self.extra = None            # 网页嗅探到的资源：解析时要带上的请求头、Cookie、标题（见 sniff_ui.py）
        self.hist = []               # 这个视频下载过的记录（后台查好的，「已下载」标记和「全部下载」用）
        self.pending_render = True   # 卡片内容还在排队等着画（一次加入很多链接时分批画）
        self.picked = None           # 用户在下拉框里手动选的清晰度（格式）：卡片重画后选回去
        self.pick = None             # 图文帖：只下其中几张（第几张的元组）；None = 全部
        self.auto_download = False   # 从选集加入：解析完自动下载
        self.from_collection = False
        self.playlet = None          # 短剧选集时取得的作品编号和分集标题
        self.collection = None       # 列表卡片（state='list'：B站 主页 / 收藏夹 / 播放列表）：选集窗口的内容

    @property
    def cover_url(self):
        return cover_url(self.video.info) if self.video else ''


class ResultCard(Card):
    """一条解析结果：上半部分随解析状态重建，下半部分是这个视频的下载进度（一直保留）。"""

    def __init__(self):
        super().__init__(radius=16)
        self.v = QVBoxLayout(self)
        self.v.setContentsMargins(14, 14, 16, 14)
        self.v.setSpacing(12)
        self.body = None
        self.tasks = QVBoxLayout()
        self.tasks.setSpacing(10)
        self.v.addLayout(self.tasks)

    def event(self, e):
        result = super().event(e)
        if e.type() in (QEvent.Resize, QEvent.LayoutRequest) and self.body is not None:
            # 滚动区按单行高度分配空间，标签、错误说明或按钮换行后要按实际宽度重新留足高度。
            height = max(0, self.v.totalHeightForWidth(self.width()))
            if self.minimumHeight() != height:
                self.setMinimumHeight(height)
        return result

    def set_body(self, w):
        if self.body is not None:
            self.v.removeWidget(self.body)
            for sp in self.body.findChildren(Spark):
                sp.set_busy(False)
            self.body.deleteLater()
        self.body = w
        self.v.insertWidget(0, w)
