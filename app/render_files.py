"""电脑版转码时的工作目录和成品。Windows 同盘改名会保留临时文件的权限。"""
import contextlib
import os
import shutil
import tempfile
import uuid

from . import task_files
from .task_files import signature


def work_dir(dst, prefix):
    folder = os.path.dirname(os.path.abspath(dst))
    path = os.path.join(folder, prefix + uuid.uuid4().hex)
    try:
        os.makedirs(path)  # 不用 0700，和下载目录里的普通文件夹一样继承权限
        return path
    except OSError:
        return tempfile.mkdtemp(prefix='vd_fallback_')


class RenderFiles:
    """只操作自己新建的文件。转码会改变长度，用文件编号识别临时输出。"""

    def __init__(self, folder, dst, original=None):
        self.folder, self.dst = folder, dst
        self.directory = signature(folder, True)
        # 只认任务开始转码前核对过的旧成品。读视频参数、建工作目录期间也可能有人放进同名文件。
        self.original = original
        self.owned = {}

    def reserve(self, name):
        path = os.path.join(self.folder, name)
        with open(path, 'xb') as f:
            info = os.fstat(f.fileno())
            self.owned[path] = [info.st_dev, info.st_ino]
        return path

    def check(self, path):
        if (not self.directory or self.directory != signature(self.folder, True)
                or not self.owned.get(path) or (signature(path) or [])[:2] != self.owned[path]):
            raise OSError('转码文件已变动，已保留原文件')

    def close(self):
        for path in self.owned:
            with contextlib.suppress(OSError):
                self.check(path)
                os.remove(path)
        if self.directory and self.directory == signature(self.folder, True):
            with contextlib.suppress(OSError):
                os.rmdir(self.folder)  # 有其他文件就保留

    def _move(self, src):
        if not self.original:
            task_files._move_new(src, self.dst)
        elif signature(self.dst) == self.original:
            os.replace(src, self.dst)
        else:
            raise OSError('保存位置的文件已变动，已保留现有文件')

    def publish(self, src):
        self.check(src)
        if not os.path.getsize(src):
            raise OSError('转码未生成有效文件')
        if not os.path.basename(self.folder).startswith('vd_fallback_'):
            self._move(src)
            return
        # 回退到系统临时目录时，同盘也要让成品继承目标目录的权限。
        parent = os.path.dirname(os.path.abspath(self.dst))
        with tempfile.NamedTemporaryFile(dir=parent, delete=False) as output:
            tmp = output.name
            info = os.fstat(output.fileno())
            identity = [info.st_dev, info.st_ino]
            try:
                with open(src, 'rb') as incoming:
                    shutil.copyfileobj(incoming, output)
                output.close()
                if (signature(tmp) or [])[:2] != identity:
                    raise OSError('临时文件已变动')
                self._move(tmp)
            finally:
                output.close()
                if (signature(tmp) or [])[:2] == identity:
                    with contextlib.suppress(OSError):
                        os.remove(tmp)
