"""设置、详情、日志、帮助和二维码。"""
import json
import os
import shutil
import tempfile
import types
import unittest
from unittest.mock import patch
from testkit import needs
from app import core, help_guide
from .sites import core_pan_url


class DetailsTest(unittest.TestCase):
    """下载好的视频的详细信息：下载时记什么、怎么显示（两端共用）"""

    INFO = {'id': 'BV1', 'title': '标题', 'extractor_key': 'BiliBili', 'uploader': 'UP主', 'timestamp': 1577835803, 'duration': 212.36,
            'view_count': 109477615, 'like_count': 9999, 'description': '  第一行\n第二行 ', 'tags': ['a', 'b', None], 'thumbnail': 'https://x/c.jpg',
            'webpage_url': 'https://b/BV1', 'formats': [
                {'format_id': 'v', 'vcodec': 'hvc1.1', 'acodec': 'none', 'width': 1920, 'height': 1080, 'fps': 29.97, 'dynamic_range': 'HDR10', 'url': 'u'},
                {'format_id': 'a', 'vcodec': 'none', 'acodec': 'mp4a.40.2', 'url': 'u'}]}

    def setUp(self):
        from app import details
        self.d = details
        self.opt = core.QualityOption('', '1080p', 'v+a', 'video', streams=[('v', 1), ('a', 1)])

    def test_collect(self):
        got = self.d.collect(self.INFO, self.opt)
        self.assertEqual((got['author'], got['pub'], got['dur'], got['desc'], got['tags']), ('UP主', 1577835803, 212.4, '第一行\n第二行', ['a', 'b']))
        self.assertEqual((got['w'], got['h'], got['vc'], got['ac'], got['hdr']), (1920, 1080, 'hvc1.1', 'mp4a.40.2', 'HDR10'))
        self.assertNotIn('date', got)
        self.assertEqual(self.d.loads(self.d.dumps(got)), got)
        # 只有日期；简介和标题一样（抖音）、B站 的「-」、B站 的透明封面都不记
        bare = self.d.collect({'id': 1, 'title': 't', 'description': 't', 'upload_date': '20240506', 'thumbnail': 'https://x/transparent.png'})
        self.assertEqual(bare, {'id': '1', 'date': '20240506'})
        self.assertNotIn('desc', self.d.collect({'title': 't', 'description': '-'}))
        self.assertEqual(len(self.d.collect({'description': 'x' * 9999})['desc']), self.d.MAX_DESC)

    def test_rows(self):
        rec = {'platform': 'B站', 'quality': '1080p] [片段 1m00s-1m20s', 'size': 50_000_000, 'ts': 1577835803, 'url': 'https://b/BV1',
               'filepath': r'D:\a.mp4', 'count': 0}
        meta = self.d.collect(self.INFO, self.opt)
        got = {name: value for name, value, _ in self.d.rows(rec, meta)}
        self.assertEqual((got['时长'], got['分辨率'], got['画面编码'], got['声音编码']), ('3:32', '1920×1080 · 30 帧', 'H.265 · HDR', 'AAC'))
        self.assertEqual((got['下载的是'], got['下载时的数据'], got['文件位置']), ('1080p · 片段 1m00s-1m20s', '播放 1.1 亿 · 点赞 9999', r'D:\a.mp4'))
        # 以文件为准：只下了一段、转过编码、没有声音
        media = {'dur': 20.02, 'w': 1280, 'h': 720, 'fps': 60.1, 'vc': 'h264', 'ac': '', 'rate': 0}
        got = {name: value for name, value, _ in self.d.rows(rec, meta, media, '「下载」文件夹')}
        self.assertEqual((got['时长'], got['分辨率'], got['画面编码'], got['声音编码'], got['总码率'], got['文件位置']),
                         ('0:20（完整视频 3:32）', '1280×720 · 60 帧', 'H.264', '没有声音', '20.0 Mbps', '「下载」文件夹'))
        # 旧版本的记录：有多少显示多少
        old = self.d.rows({**rec, 'uploader': '作者'}, {})
        self.assertEqual([n for n, _, _ in old], ['作者', '平台', '下载的是', '大小', '下载时间', '文件位置', '原链接'])
        self.assertIn('作者：作者\n平台：B站', self.d.as_text('标题', old))
        self.assertEqual([self.d.codec_name(x) for x in ('avc1.64', 'x-vnd', 'none', None, 'dvh1.08')], ['H.264', 'x-vnd', '', '', '杜比视界'])

    def test_generic_history_after_downgrade(self):
        from app.history import History, video_key
        box = self.enterContext(tempfile.TemporaryDirectory())
        path = os.path.join(box, 'roundtrip.db')
        a = dict(extractor_key='Generic', id='same', webpage_url='https://media.example/a/same.mp4')
        b = dict(a, webpage_url='https://media.example/b/same.mp4')
        h = History(path)
        original = h.add_record(video_key(a), 'a', '网页', '', a['webpage_url'], 'HD', 'first', 4)
        h.rename(original, '保留原名')
        old = h.add_parse('video', video_key(a), 'a', '网页', '', a['webpage_url'])
        h.rename_parse(old, '最初解析')
        # 旧程序看见更高的库版本仍可写入。先有新版记录，再写两条旧格式记录。
        second = h.add_record('Generic:same', 'b', '网页', '', b['webpage_url'], 'HD', 'second', 5)
        h.move([second], 7)
        new = h.add_parse('video', 'Generic:same', 'b', '网页', '', b['webpage_url'])
        h.rename_parse(new, '保留分组')
        h.add_record('generic:empty', 'no url', '网页', '', '', 'HD', 'third', 6)
        h.conn.close()
        for _ in range(2):
            h = History(path)
            try:
                self.assertEqual([r['filepath'] for r in h.lookup(b)], ['second'])
                self.assertEqual([r['filepath'] for r in h.lookup(a)], ['first'])
                self.assertEqual(h.record(original)['title'], '保留原名')
                self.assertEqual(h.record(second)['section_id'], 7)
                self.assertEqual(h.lookup_key('generic:empty')[0]['filepath'], 'third')
                self.assertEqual(h.add_parse('video', video_key(b), 'b', '网页', '', b['webpage_url']), new)
                self.assertEqual(h.parse_count(), 2)
                self.assertEqual({r['title'] for r in h.parses()}, {'最初解析', '保留分组'})
            finally:
                h.conn.close()

    def test_reopened_generic_collision(self):
        from app.history import History, video_key
        box = self.enterContext(tempfile.TemporaryDirectory())
        path = os.path.join(box, 'collision.db')
        a = dict(extractor='generic', id='same', webpage_url='https://media.example/a.mp4')
        h = History(path)
        first = h.add_parse('video', video_key(a), 'first', '网页', '', a['webpage_url'])
        other = h.add_parse('video', 'generic:same', 'second', '网页', '', a['webpage_url'])
        h.rename_parse(other, '旧版改名')
        h.conn.close()
        h = History(path)
        self.addCleanup(h.conn.close)
        self.assertEqual(h.add_parse('video', video_key(a), 'current', '网页', '', a['webpage_url']), first)
        self.assertEqual({p['id']: p['title'] for p in h.parses()}, {first: 'current', other: '旧版改名'})
        # 旧版第三次写同名不同来源，不能再占用已经核实来源的旧行。
        next_id = h.add_parse('video', 'generic:same', 'third', '网页', '', 'https://media.example/b.mp4')
        self.assertNotIn(next_id, {first, other})

    def test_generic_history_upgrade(self):
        from app.history import History, video_key
        box = self.enterContext(tempfile.TemporaryDirectory())
        path = os.path.join(box, 'old.db')
        a = dict(extractor_key='Generic', id='same', webpage_url='https://media.example/play.mp4?id=a')
        b = dict(a, webpage_url='https://media.example/play.mp4?id=b')
        h = History(path)
        rec = h.add_record('Generic:same', 't', '网页', '', a['webpage_url'], 'mp4', 'A', 10)
        h.rename(rec, '原有名称')
        h.move([rec], 3)
        row = h.add_parse('video', 'Generic:same', 't', '网页', '', a['webpage_url'])
        h.rename_parse(row, '解析过的条目')
        h.add_record('Generic:unknown', 'old', '网页', '', '', 'mp4', 'unknown', 5)
        h.conn.execute('PRAGMA user_version=9')
        h.conn.commit()
        h.conn.close()

        h = History(path)
        self.addCleanup(h.conn.close)
        self.assertEqual(h.lookup(b), [])
        self.assertEqual(h.lookup(a)[0]['filepath'], 'A')
        self.assertEqual(h.add_parse('video', video_key(a), 't', '网页', '', a['webpage_url']), row)
        self.assertEqual(h.parses()[0]['title'], '解析过的条目')
        h.add_record(video_key(b), 't', '网页', '', b['webpage_url'], 'mp4', 'B', 20)
        self.assertEqual(h.count(), 3)
        self.assertEqual((h.record(rec)['title'], h.record(rec)['section_id']), ('原有名称', 3))
        self.assertEqual(h.lookup_key('Generic:unknown')[0]['filepath'], 'unknown')
        self.assertNotIn('id=a', video_key(a))
        self.assertNotEqual(video_key(a), video_key(dict(a, id='other')))
        self.assertEqual(video_key(self.INFO), video_key(dict(self.INFO, webpage_url='https://b.example/short')))

    def test_history(self):
        """存进数据库再读出来；旧版本的数据库升级后照样能用"""
        from app.history import History
        box = tempfile.mkdtemp(prefix='vd_det_')
        self.addCleanup(shutil.rmtree, box, True)
        path = os.path.join(box, 'h.db')
        h = History(path)
        a = h.add_record('k:1', 't', 'B站', 'u', 'url', '1080p', 'p', 1, meta=self.d.collect(self.INFO, self.opt))
        b = h.add_record('k:2', 't2', 'X', 'u', 'url', '720p', 'p2', 1)
        self.assertEqual((h.details([a, b, 999])[a]['author'], h.details([b]), h.details([])), ('UP主', {b: {}}, {}))
        self.assertNotIn('meta', h.recent()[0])         # 列表里不带：简介可能很长
        self.assertEqual((h.record(a), h.record(999)), (h.recent()[1], None))
        h.conn.execute('ALTER TABLE downloads DROP COLUMN meta')
        h.conn.execute('PRAGMA user_version=7')
        h.conn.commit()
        h.conn.close()
        h = History(path)                               # 从旧版本升级
        c = h.add_record('k:3', 't3', 'X', 'u', 'url', '720p', 'p3', 1, meta={'dur': 5})
        self.assertEqual((h.details([a, c]), h.count()), ({a: {}, c: {'dur': 5}}, 3))
        h.conn.close()


@needs('PySide6')
class RecentDirsTest(unittest.TestCase):
    """只用隔离配置和自建目录，经过真实的选择、菜单和任务创建入口。"""

    def setUp(self):
        import shiboken6
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication, QPushButton, QWidget
        from app import config
        from app.gui import MainWindow
        self.app = QApplication.instance() or QApplication([])
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(config, 'CONFIG_PATH', os.path.join(self.root, 'config.json')))
        self.a, self.b = [os.path.join(self.root, x) for x in ('保存 A', 'B & C')]
        for d in (self.a, self.b):
            os.mkdir(d)
        config.write_json(config.CONFIG_PATH, {'download_dir': self.root})
        win = self.win = QWidget()
        self.addCleanup(shiboken6.delete, win)
        win.folder_btn = QPushButton(win)
        win.notify = lambda *_: None
        for name in ('_choose_dir', '_set_dir', '_open_dir', '_update_folder_btn', '_folder_menu'):
            setattr(win, name, types.MethodType(getattr(MainWindow, name), win))
        win.settings = config.Settings.load()

    def menu(self, card=None):
        from PySide6.QtWidgets import QMenu
        from app import ui
        m = QMenu(self.win)
        m.exec = lambda *_: None
        with patch.object(ui, 'popup_menu', return_value=m):
            (card or self.win)._folder_menu()
        return m

    def test_switch(self):
        from PySide6.QtWidgets import QFileDialog
        from app import config, ui
        from app.results_page import ResultsPage
        from app.settings_dialog import SettingsPanel
        win, a, b = self.win, self.a, self.b
        self.assertEqual(win.settings.recent_dirs, [])
        with patch.object(QFileDialog, 'getExistingDirectory', side_effect=[a, b, '']):
            win._choose_dir()
            SettingsPanel._change_dir(types.SimpleNamespace(win=win, s=win.settings, dir_desc=win.folder_btn))
            win._choose_dir()
        win.settings = config.Settings.load()
        self.assertEqual(win.settings.download_dir, b)
        acts = [x for x in self.menu().actions() if x.isCheckable()]
        self.assertEqual([x.data() for x in acts], [b, a])
        self.assertTrue(acts[0].isChecked())

        tasks = []
        win.manager = types.SimpleNamespace(tasks=tasks, add=tasks.append)
        win.cloud_wanted = lambda: False
        win.task_row, win.rows = {}, {}
        opt = types.SimpleNamespace(kind='video', size=1, selection='A')
        for i in range(3):
            if i == 2:
                acts[1].trigger()
            video = types.SimpleNamespace(info={'id': str(i), 'extractor': 'demo'})
            win.rows[i] = types.SimpleNamespace(video=video, state='ok', hist=[],
                                                combo=types.SimpleNamespace(currentData=lambda: opt))
            self.assertTrue(ResultsPage._download_row(win, i, quiet=True))
            if i == 0:
                tasks[0].status = core.RUNNING
        self.assertEqual(config.Settings.load().download_dir, a)
        self.assertEqual(config.Settings.load().recent_dirs, [a, b])
        files = [os.path.join(a, '我的文件'), os.path.join(b, '其他任务.part')]
        for path in files:
            with open(path, 'wb') as f:
                f.write(b'unchanged')
        before = [os.stat(path).st_mtime_ns for path in files]
        next(x.menu() for x in self.menu().actions() if x.menu()).actions()[0].trigger()
        self.assertEqual(config.Settings.load().recent_dirs, [b])
        clear = self.menu().actions()[-1]
        with patch.object(ui, 'confirm', side_effect=[False, True]):
            clear.trigger()
            self.assertEqual(win.settings.recent_dirs, [b])
            clear.trigger()
        self.assertEqual(config.Settings.load().recent_dirs, [])
        self.assertEqual(config.Settings.load().download_dir, a)
        self.assertEqual([t.out_dir for t in tasks], [b, b, a])
        self.assertEqual([os.stat(path).st_mtime_ns for path in files], before)
        for path in files:
            with open(path, 'rb') as f:
                self.assertEqual(f.read(), b'unchanged')

    def test_limit_and_unavailable(self):
        from app import config, ui
        win = self.win
        paths = [os.path.join(self.root, '目录' + str(i)) for i in range(11)]
        for d in paths:
            os.mkdir(d)
            self.assertTrue(win._set_dir(d))
        self.assertEqual(config.Settings.load().recent_dirs, paths[:0:-1])
        self.assertTrue(win._set_dir(paths[1] + os.sep + '.' + os.sep))
        saved = [paths[1], *paths[:1:-1]]
        self.assertEqual(config.Settings.load().recent_dirs, saved)
        if os.name == 'nt':
            self.assertEqual(config.recent_folders([self.a, self.a.upper() + '/']), [self.a])
        self.assertEqual(config.recent_folders([None, [], 'a', 'a\0b', self.a]), [self.a])
        os.rmdir(paths[2])
        with patch.object(ui, 'alert') as alert:
            next(x for x in self.menu().actions() if x.data() == paths[2]).trigger()
            self.assertFalse(os.path.exists(paths[2]))
            with patch.object(os.path, 'isdir', return_value=False):
                self.assertFalse(win._set_dir(paths[3]))
            with patch.object(tempfile, 'TemporaryFile', side_effect=PermissionError()):
                self.assertFalse(win._set_dir(paths[4]))
            with patch.object(win.settings, 'save', side_effect=OSError()):
                self.assertFalse(win._set_dir(paths[5]))
            self.assertEqual(alert.call_count, 4)
        self.assertEqual(win.settings.recent_dirs, saved)
        self.assertEqual(win.settings.download_dir, paths[1])
        self.assertEqual(config.Settings.load().recent_dirs, saved)

    def test_card_scopes(self):
        from unittest.mock import Mock
        from PySide6.QtWidgets import QFileDialog, QPushButton, QWidget
        from app.pan_ui import PanCard, PanMixin
        from app.tg_ui import TgCard, TgMixin
        win = self.win
        win.settings.subfolder = 'platform'
        self.assertTrue(win._set_dir(self.a))
        pan = PanMixin.pan_save_dir(win, 'quark')
        tg = TgMixin.tg_save_dir(win, '频道')
        self.assertEqual(os.path.dirname(pan), self.a)
        self.assertEqual(tg, os.path.join(self.a, 'Telegram', '频道'))
        cards = []
        for cls, original in ((PanCard, pan), (TgCard, tg)):
            card = QWidget(win)
            card.win, card.save_dir, card.list, card.folder_btn = win, original, Mock(), QPushButton(card)
            for name in ('_choose_dir', '_set_dir', '_update_folder_btn', '_folder_menu'):
                setattr(card, name, types.MethodType(getattr(cls, name), card))
            card._open_dir = Mock()
            cards.append(card)
        self.assertEqual(win.settings.recent_dirs, [self.a])
        with patch.object(QFileDialog, 'getExistingDirectory', return_value=self.b):
            cards[0]._choose_dir()
        self.assertEqual(cards[1].save_dir, tg)
        next(x for x in self.menu(cards[1]).actions() if x.data() == self.b).trigger()
        cards[1].list.refresh_marks.assert_called_once()
        next(x for x in self.menu(cards[0]).actions() if x.data() == self.a).trigger()
        self.assertEqual([c.save_dir for c in cards], [self.a, self.b])
        self.assertEqual(win.settings.download_dir, self.a)
        self.assertEqual(win.settings.recent_dirs, [self.a, self.b])


@needs('PySide6')
class SettingsPanelTest(unittest.TestCase):
    """设置面板（不打开窗口）"""
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_pan_only_recheck(self):
        import shiboken6
        from unittest.mock import Mock
        from PySide6.QtWidgets import QVBoxLayout, QWidget, QPushButton
        from app import browser, site_login
        from app.settings_dialog import SettingsPanel
        host = QWidget()
        self.addCleanup(shiboken6.delete, host)
        calls = []
        eng = types.SimpleNamespace(alive=True, call=lambda m, p, cb: calls.append((m, p, cb)))
        panel = self._pan_panel(eng, {'quark': None})
        panel.sites_box = QVBoxLayout(host)
        panel.site_other, panel.site_other_btn, panel.site_other_desc = Mock(), Mock(), Mock()
        for name in ('_row', 'refresh_sites', '_recheck_logins'):
            setattr(panel, name, types.MethodType(getattr(SettingsPanel, name), panel))
        panel._check_sites = Mock()
        with patch.object(site_login, 'status', return_value={}), patch.object(site_login, 'listed', return_value=[]), \
                patch.object(browser, 'available', return_value=False), patch.object(browser, 'find_browser', return_value=('', '')):
            # 打开设置时网站先画好，网盘账号是随后才回来的。
            panel.refresh_sites(check=False)
            self.assertTrue(panel._login_check.isHidden())
            SettingsPanel.refresh_pan_accounts(panel)
            calls.pop()[2]([dict(provider='quark', loggedIn=True)], '')
            self.assertFalse(panel._login_check.isHidden())
            buttons = [b for b in host.findChildren(QPushButton) if b.text() == '重新检查' and b.isEnabled()]
            self.assertEqual(len(buttons), 1)
            buttons[0].click()
            self.assertEqual([(m, p) for m, p, _ in calls], [('refreshAccount', dict(provider='quark', force=True))])
            panel._check_sites.assert_not_called()
            old = calls.pop()[2]
            # 正在重读账号时，设置页又按旧清单发出一次检查。退出后的结果应当优先。
            SettingsPanel.refresh_pan_accounts(panel)
            panel._check_pans()
            calls[0][2]([dict(provider='quark', loggedIn=False)], '')
            for callback in (old, calls[1][2]):
                callback(dict(provider='quark', loggedIn=True, expired=True), '')
            self.assertFalse(panel.pan_accounts['quark']['loggedIn'])
            self.assertTrue(panel._login_check.isHidden())
            self.assertEqual(panel.win.rechecked, [])

    def test_stage_login_gate(self):
        import shiboken6
        from unittest.mock import Mock
        from PySide6.QtWidgets import QWidget, QPushButton, QLabel
        from app.pan_ui import PanCard
        for provider in ('baidu', 'quark', 'pikpak'):
            with self.subTest(provider=provider):
                host = QWidget()
                self.addCleanup(shiboken6.delete, host)
                card = types.SimpleNamespace(provider=provider, stage_row=host, stage_btn=QPushButton(host),
                                             stage_icon=QLabel(host), stage_label=QLabel(host), dl_btn=QPushButton(host),
                                             _stage_blocked=False, adding=False, tree=Mock(), result={},
                                             win=types.SimpleNamespace(settings_panel=None))
                PanCard._show_stage(card, dict(text='登录已失效', warn=True, login=True))
                self.assertFalse(card.stage_btn.isHidden())
                self.assertEqual(card.dl_btn.isEnabled(), provider == 'pikpak')
                PanCard._show_stage(card, dict(text='已重新检查', warn=False, login=False))
                self.assertTrue(card.stage_btn.isHidden())
                self.assertTrue(card.dl_btn.isEnabled())

    def test_pan_rows_refreshed_twice(self):
        """在设置里登录网盘，登录完会连着刷新两次：每一行还是只有一份按钮（#31：以前变成两份）"""
        import shiboken6
        from PySide6.QtWidgets import QHBoxLayout, QWidget

        from app import pan
        from app.settings_dialog import SettingsPanel, _Desc
        waiting, rows = [], {}
        for p in pan.LOGIN_PROVIDERS:
            host = QWidget()
            rows[p] = _Desc(), QHBoxLayout(host)
            for w in (host, rows[p][0]):
                self.addCleanup(shiboken6.delete, w)        # 留到程序退出时再删，顺序不对会崩
        eng = types.SimpleNamespace(alive=False, error='', call=lambda method, params, cb: waiting.append(cb))
        panel = self._pan_panel(eng, rows)

        def buttons(p):
            box = rows[p][1]
            return [box.itemAt(i).widget().text() for i in range(box.count())]

        def answer(logged_in):
            for cb in waiting:
                cb([{'provider': p, 'loggedIn': p == logged_in} for p in pan.LOGIN_PROVIDERS], None)
            waiting.clear()
        SettingsPanel.refresh_pan_accounts(panel)
        self.assertIn('正在启动', rows['quark'][0].text())
        eng.alive = True
        SettingsPanel.refresh_pan_accounts(panel)
        answer('')
        self.assertEqual(buttons('quark'), ['扫码登录'])
        SettingsPanel.refresh_pan_accounts(panel)
        SettingsPanel.refresh_pan_accounts(panel)
        answer('quark')
        self.assertEqual(buttons('quark'), ['重新扫码', '退出登录'])
        self.assertEqual(buttons('baidu'), ['扫码登录'])
        self.assertEqual(buttons('pikpak'), ['登录'])          # 在浏览器里登录，不是扫码
        SettingsPanel.refresh_pan_accounts(panel)
        answer('pikpak')
        self.assertEqual(buttons('pikpak'), ['重新登录', '退出登录'])

    @staticmethod
    def _pan_panel(eng, rows, page='别的页'):
        """只有网盘账号那几行的假设置面板"""
        from app.settings_dialog import SettingsPanel
        rechecked = []
        panel = types.SimpleNamespace(win=types.SimpleNamespace(pan=eng, rechecked=rechecked, pan_recheck_cards=rechecked.append),
                                      _login_check=None, _pan_check_seq=0, _pan_list_seq=0,
                                      pan_rows=rows, pan_accounts={}, pan_busy=False,
                                      pages={'network': '网络与登录'}, stack=types.SimpleNamespace(currentWidget=lambda: page))
        panel._pan_login = panel._pan_logout = lambda p: None
        panel._show_pan_account = lambda a, offline=False: SettingsPanel._show_pan_account(panel, a, offline)
        panel._check_pans = lambda force=False: SettingsPanel._check_pans(panel, force)
        panel._sync_login_check = lambda: SettingsPanel._sync_login_check(panel)
        return panel

    def test_pan_login_checked(self):
        """设置里要真的去问网盘登录还有没有效：123云盘失效了一个月，以前一直写着「已登录」（2026-12-12）"""
        import shiboken6
        from PySide6.QtWidgets import QHBoxLayout, QWidget

        from app import pan
        from app.settings_dialog import SettingsPanel, _Desc
        asked, rows = [], {}
        for p in pan.LOGIN_PROVIDERS:
            host = QWidget()
            rows[p] = _Desc(), QHBoxLayout(host)
            for w in (host, rows[p][0]):
                self.addCleanup(shiboken6.delete, w)
        eng = types.SimpleNamespace(alive=True, error='', call=lambda m, params, cb: asked.append((m, params, cb)))
        panel = self._pan_panel(eng, rows, '网络与登录')

        def buttons(p):
            box = rows[p][1]
            return [(box.itemAt(i).widget().text(), box.itemAt(i).widget().objectName()) for i in range(box.count())]

        def acc(p, **k):
            return {'provider': p, 'loggedIn': True, 'nickname': '甲', 'vip': '', **k}
        SettingsPanel.refresh_pan_accounts(panel)
        self.assertEqual([m for m, *_ in asked], ['accounts'])
        asked.pop()[2]([acc('pan123'), acc('baidu'), acc('pikpak'), {'provider': 'quark', 'loggedIn': False},
                        {'provider': 'mega', 'loggedIn': False}], None)
        self.assertEqual(rows['pan123'][0].text(), '已登录：甲')                # 还没问到
        self.assertEqual([(m, p['provider'], p['force']) for m, p, _ in asked],    # 没登录的、Mega 不问
                         [('refreshAccount', x, False) for x in ('pan123', 'baidu', 'pikpak')])
        keep = rows['baidu'][1].itemAt(0).widget()
        asked[0][2](acc('pan123', checked=True, expired=True), None)
        asked[1][2](acc('baidu', checked=True, vip='普通用户'), None)
        asked[2][2](None, '连不上')
        self.assertEqual(rows['pan123'][0].text(), '登录已经失效（甲）：点右边的「重新扫码」再登一次')
        self.assertEqual(rows['pan123'][0].objectName(), 'metaError')               # 红字
        self.assertEqual(buttons('pan123'), [('重新扫码', 'primary'), ('退出登录', 'danger')])
        self.assertEqual(rows['baidu'][0].text(), '登录有效：甲 · 普通用户')
        self.assertIs(rows['baidu'][1].itemAt(0).widget(), keep)                    # 按钮没变就不重画
        self.assertEqual(rows['pikpak'][0].text(), '已登录：甲 · 没连上 PikPak，不知道登录还有没有效')
        self.assertEqual(rows['quark'][0].objectName(), 'rowDesc')
        asked.clear()
        # 登录窗口开着的时候问到了：不能重画（会删掉正在响应点击的按钮），记着，关了再刷新
        panel.pan_busy = True
        SettingsPanel._check_pans(panel, True)
        self.assertTrue(all(p['force'] for _, p, _ in asked))
        self.assertEqual(panel.win.rechecked, [])
        asked[0][2](acc('pan123', checked=True), None)
        asked[1][2](acc('baidu', checked=True, vip='普通用户'), None)
        self.assertEqual(panel.win.rechecked, ['pan123'])       # 原来以为失效、其实有效：已经打开的分享重新看一下
        self.assertIn('失效', rows['pan123'][0].text())
        panel.pan_busy = False
        panel._show_pan_account(panel.pan_accounts['pan123'])
        self.assertEqual(rows['pan123'][0].text(), '登录有效：甲')
        self.assertEqual(buttons('pan123'), [('重新扫码', ''), ('退出登录', 'danger')])
        # 正在浏览的分享也要看到新确认的失效。回复不完整，不能清掉之前的账号或断定失效。
        asked.clear()
        SettingsPanel._check_pans(panel, True)
        next(cb for _, p, cb in asked if p['provider'] == 'baidu')(dict(provider='baidu'), None)
        self.assertTrue(panel.pan_accounts['baidu']['loggedIn'])
        self.assertIn('没连上', rows['baidu'][0].text())
        next(cb for _, p, cb in asked if p['provider'] == 'pikpak')(acc('pikpak', expired=True), None)
        self.assertEqual(panel.win.rechecked, ['pan123', 'pikpak'])
        # 问的时候退出了登录：结果回来不能又写成「登录有效」
        asked.clear()
        SettingsPanel._check_pans(panel)
        panel.pan_accounts['baidu'] = {'provider': 'baidu', 'loggedIn': False}
        panel._show_pan_account(panel.pan_accounts['baidu'])
        next(cb for _, p, cb in asked if p['provider'] == 'baidu')(None, '还没有登录')
        self.assertTrue(rows['baidu'][0].text().startswith('未登录'))

    def test_rebound_file_action(self):
        import shiboken6
        from app import pan, pan_ui
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        sent = []
        tasks = {k: dict(id=k, status=pan.FAILED, name=k) for k in ('a', 'b')}
        eng = types.SimpleNamespace(tasks=tasks, call=lambda *a: sent.append(a))
        row = pan_ui._FileRow(types.SimpleNamespace(pan=eng))
        self.addCleanup(shiboken6.delete, row)
        row.bind(tasks['a'])
        row.show()
        self.app.processEvents()
        QTest.mousePress(row.action, Qt.LeftButton)
        row.bind(tasks['b'])
        QTest.mouseRelease(row.action, Qt.LeftButton)
        self.assertEqual(sent, [])
        row.action.click()
        self.assertEqual(sent, [('resume', {'id': 'b'})])

    def test_pan_folder_preview_retry(self):
        """后页断线，不能让已显示的条目消失，也不能把取消的文件变成整夹下载。"""
        import shiboken6
        from app import pan_ui
        from PySide6.QtCore import Qt

        replies, messages = [], []
        engine = types.SimpleNamespace(list_progress=types.SimpleNamespace(connect=lambda cb: None),
                                       call=lambda method, params, cb: replies.append(cb))
        card = types.SimpleNamespace(engine=engine, session='test', adding=False, _stage_blocked=False,
                                     win=types.SimpleNamespace(notify=lambda msg, role: messages.append(msg)))
        tree = card.tree = pan_ui.PanTree(card)
        self.addCleanup(shiboken6.delete, tree)
        tree.add_entries(None, [dict(id='dir', name='文件夹', isDir=True), dict(id='other', name='旁边')])
        folder = tree.topLevelItem(0)
        entries = [dict(id=str(i), name=f'文件{i}', size=i) for i in range(1, 1001)]
        preview = dict(sessionId='test', dirId='dir', loaded=100, total=1000, entries=entries[:100])
        folder.setExpanded(True)
        tree._on_list_progress(preview)
        folder.child(1).setCheckState(0, Qt.Unchecked)
        self.assertTrue(tree.loading_partly_picked())
        replies.pop()(None, '断线')
        self.assertEqual((folder.isExpanded(), folder.childCount(), folder.checkState(0)),
                         (True, 100, Qt.PartiallyChecked))
        self.assertIn('重试', folder.text(1))
        self.assertIn('断线', messages[-1])
        folder.setExpanded(False)
        tree.apply_filter('旁边')
        pan_ui.PanCard.download(card)
        self.assertIn('重试', messages[-1])
        self.assertFalse(card.adding)
        tree.clear_filter()
        folder.setExpanded(True)
        tree._on_list_progress(preview)
        replies.pop()(entries, '')
        self.assertEqual(folder.childCount(), 1000)
        self.assertFalse(tree.loading_partly_picked())
        self.assertEqual([e['id'] for e in tree.picked()], [e['id'] for e in entries if e['id'] != '2'] + ['other'])

    def test_pan_changed_preview(self):
        """完整结果中同一个 ID 已换了文件，不能再交出旧文件名或把新件自动加入。"""
        import shiboken6
        from app import pan_ui
        replies, messages = [], []
        engine = types.SimpleNamespace(list_progress=types.SimpleNamespace(connect=lambda cb: None),
                                       call=lambda method, params, cb: replies.append(cb))
        card = types.SimpleNamespace(engine=engine, session='test', adding=False,
                                     win=types.SimpleNamespace(notify=lambda msg, role: messages.append(msg)))
        tree = card.tree = pan_ui.PanTree(card)
        self.addCleanup(shiboken6.delete, tree)
        tree.add_entries(None, [dict(id='dir', name='文件夹', isDir=True), dict(id='other', name='旁边')])
        folder = tree.topLevelItem(0)
        folder.setExpanded(True)
        first = dict(id='1', name='原文件', size=10)
        tree._on_list_progress(dict(sessionId='test', dirId='dir', entries=[first]))
        replies.pop()([dict(first, name='新文件'), dict(id='2', name='第二项')], '')
        self.assertEqual(folder.child(0).text(0), '新文件')
        self.assertEqual([e['id'] for e in tree.picked()], ['other'])
        self.assertIn('重新勾选', messages[-1])

    def test_batch_pages(self):
        from . import _TMP
        import shiboken6
        from app import pan, pan_ui
        from PySide6.QtWidgets import QScrollArea
        for provider, n in [('quark', k) for k in (3, 100, 101, 200, 201, 1000)] + [('baidu', 201)]:
            with self.subTest(provider=provider, total=n):
                sent = []
                tasks = {str(i): dict(id=str(i), name=f'{i:04d}' + '长名称' * 40, size=100, status=pan.RUNNING)
                         for i in range(1, n + 1)}
                eng = types.SimpleNamespace(alive=True, tasks=tasks, call=lambda *a: sent.append(a))
                win = types.SimpleNamespace(pan=eng, cloud_status=lambda g: ('', None),
                                            pan_pause_batch=lambda b: sent.append('pause'),
                                            pan_resume_batch=lambda b: sent.append('resume'))
                batch = pan.Batch(dict(id=1, provider=provider, share_id='', title='测试', url='', save_dir=_TMP,
                                       task_ids=tasks, ts=0, state='active', record_id=0))
                view = pan_ui.PanBatchView(win, batch, False)
                area = QScrollArea()
                self.addCleanup(shiboken6.delete, area)
                area.setWidgetResizable(True)
                area.resize(600, 360)
                area.setWidget(view)
                view.more_btn.click()
                area.show()
                self.app.processEvents()
                bar = area.verticalScrollBar()
                bar.setValue(bar.maximum())
                pos = bar.value()
                def rows():
                    return [view.files_box.itemAt(i).widget() for i in range(view.files_box.count())
                            if not view.files_box.itemAt(i).widget().isHidden()]
                before = rows()
                tasks['1']['downloaded'] = 45
                view.refresh()
                self.app.processEvents()
                self.assertTrue(view.expanded)
                self.assertEqual(bar.value(), pos)
                self.assertEqual(len(set(rows()) & set(before)), len(before), f'共 {n}，能看到 {len(before)} 行')
                seen = []
                for page in range((n - 1) // view.PAGE_SIZE + 1):
                    if page:
                        view.next_page.click()
                    self.assertLessEqual(len(rows()), view.PAGE_SIZE)
                    seen.extend(r.task_id for r in rows())
                self.assertEqual(seen, list(tasks))
                view.more_btn.click()
                self.assertFalse(view.expanded)
                view.more_btn.click()
                last = rows()[-1]
                self.assertEqual(last.task_id, str(n))
                view.b1.click()
                for t in tasks.values():
                    t['status'] = pan.PAUSED
                view.refresh()
                view.b1.click()
                tasks[str(n)] = dict(tasks[str(n)], status=pan.FAILED, error='测试失败')
                view.refresh()
                last.action.click()
                self.assertEqual(sent, ['pause', 'resume', ('resume', {'id': str(n)})])
                tasks[str(n)]['status'] = pan.COMPLETED
                view.refresh()
                self.assertIs(last, rows()[-1])
                self.assertTrue(last.action.isHidden())
                area.close()

    def test_pan_batch_refresh_and_reconnect(self):
        """用引擎实际事件刷新，千项批次的末页不能被重连时的空列表重置。"""
        from . import _TMP
        import shiboken6
        from app import pan, pan_ui
        from PySide6.QtCore import Qt
        eng = pan.Engine()
        self.addCleanup(shiboken6.delete, eng)
        eng.alive = True
        tasks = [dict(id=str(i), name=f'文件{i}', size=10000000, status=pan.PAUSED) for i in range(1, 1001)]
        tasks[-1]['status'] = pan.RUNNING
        eng._on_task_list(tasks, '', 0)
        batch = pan.Batch(dict(id=1, provider='quark', share_id='', title='文件夹', url='', save_dir=_TMP,
                               task_ids=[t['id'] for t in tasks], ts=0, state='active', record_id=0))
        view = pan_ui.PanBatchView(types.SimpleNamespace(pan=eng, cloud_status=lambda g: ('', None)), batch, False)
        self.addCleanup(shiboken6.delete, view)
        eng.tasks_changed.connect(lambda *_: view.refresh())
        eng.progress.connect(lambda *_: view.refresh())
        view.more_btn.click()
        view.last_page.click()
        for speed in (8000000, 100000, 0, 2000000):
            eng._dispatch(dict(event='progress', data=dict(items=[dict(id='1000', speed=speed, downloaded=3000000)])))
            self.assertEqual(batch.stats(eng)['speed'], speed)
            self.assertEqual('/s' in view.detail.accessibleName(), bool(speed))
            self.assertEqual((view.expanded, view.page, view.file_rows[-1].task_id), (True, 19, '1000'))
        failed = dict(tasks[-1], status=pan.FAILED, error='EOF')
        eng._dispatch(dict(event='tasks', data=dict(updated=[failed])))
        self.assertIn('EOF', view.reason.text())
        self.assertTrue(view.login_btn.isHidden())
        eng._dispatch(dict(event='tasks', data=dict(updated=[dict(failed, notice='保留原有文件')])))
        with self.subTest('明细中新增提示'):
            self.assertIn('保留原有文件', view.file_rows[-1].state.toolTip())
        eng._clear_progress()
        eng.alive = True
        view.refresh()
        with self.subTest('重连中不能误报删除'):
            self.assertNotIn('删除', view.status.text())
        eng._dispatch(dict(event='tasks', data=dict(updated=tasks[:2])))
        self.assertTrue(all(row.isHidden() for row in view.file_rows))
        self.assertEqual(view.status.text(), '等待中')
        self.assertTrue(view.more_btn.isHidden())
        self.assertFalse(view.b1.isEnabled())
        removals = []
        view.win.pan_delete_batch = lambda b: removals.append(len(b.task_ids))
        view.b2.click()
        self.assertEqual(removals, [])
        self.assertNotEqual(view.contextMenuPolicy(), Qt.CustomContextMenu)
        eng._on_task_list(tasks, '', 0)
        self.assertEqual((view.expanded, view.page, view.file_rows[-1].task_id), (True, 19, '1000'))
        self.assertFalse(view.file_rows[-1].isHidden())
        # 重连失败可以重试；完整列表确认只剩一项时正常显示这一项。
        eng._clear_progress()
        eng.alive = True
        eng._dispatch(dict(event='tasks', data=dict(updated=tasks[:2])))
        eng._on_task_list(None, '失败', 0)
        view.refresh()
        self.assertIn('读取失败', view.status.text())
        with patch.object(view.win, '_pan_retry_engine', create=True) as retry:
            view.b1.click()
            retry.assert_called_once()
        eng._on_task_list(tasks[:1], '', 0)
        self.assertEqual(view.status.text(), '已暂停')
        self.assertTrue(view.b1.isEnabled())
        self.assertTrue(view.b2.isEnabled())
        self.assertEqual(view.contextMenuPolicy(), Qt.CustomContextMenu)

    def test_batch_login_button(self):
        """没登录、登录失效造成的失败：卡片上直接给登录按钮；登录好了只重试这些，别的原因失败的、别的网盘的不动"""
        import shiboken6
        from unittest import mock

        from app import pan, pan_ui
        sent = []

        def task(i, provider, status, err='', need=False):
            return {'id': i, 'provider': provider, 'name': f'{i}.zip', 'size': 10, 'status': status, 'error': err, 'needLogin': need}
        eng = types.SimpleNamespace(alive=True, error='', call=lambda *a: sent.append(a), tasks={
            'a': task('a', 'pan123', pan.FAILED, '123云盘登录已失效，请重新登录', True),
            'b': task('b', 'pan123', pan.FAILED, '123云盘：文件被删除了'),
            'c': task('c', 'baidu', pan.FAILED, '百度网盘需要登录后才能下载', True),
            'd': task('d', 'pan123', pan.RUNNING)})

        def batch(provider, *ids):
            return pan.Batch({'id': 1, 'provider': provider, 'share_id': '', 'title': '测试', 'url': '', 'save_dir': 'D:\\x',
                              'task_ids': ids, 'ts': 0, 'state': 'active', 'record_id': 0})
        logins = []
        win = types.SimpleNamespace(pan=eng, cloud_status=lambda g: ('', None), pan_login=logins.append)
        for compact in (True, False):
            view = pan_ui.PanBatchView(win, batch('pan123', 'a'), compact)
            self.addCleanup(shiboken6.delete, view)
            self.assertFalse(view.login_btn.isHidden())
            self.assertEqual(view.login_btn.text(), '登录 123云盘')
            self.assertIn('失效', view.reason.text())
            view.login_btn.click()
            self.assertEqual(logins.pop(), 'pan123')
            eng.tasks['a']['status'] = pan.QUEUED        # 登录好了，接着下
            view.refresh()
            self.assertTrue(view.login_btn.isHidden())
            eng.tasks['a']['status'] = pan.FAILED
            for ids in (('b',), ('a', 'd'), ('没有这个任务',)):      # 别的原因；还有在下的；任务已经删了
                view = pan_ui.PanBatchView(win, batch('pan123', *ids), compact)
                self.addCleanup(shiboken6.delete, view)
                self.assertTrue(view.login_btn.isHidden(), ids)

        class Dialog:
            account = {'nickname': '甲'}

            def __init__(self, *a):
                pass

            def exec(self):
                return True
        rechecked = []
        host = types.SimpleNamespace(pan=eng, settings_panel=None, pan_recheck_cards=rechecked.append, notify=lambda *a: None)
        with mock.patch.object(pan_ui, 'QRLoginDialog', Dialog):
            self.assertTrue(pan_ui.PanMixin.pan_login(host, 'pan123'))
        self.assertEqual(rechecked, ['pan123'])
        self.assertEqual(sent, [('resumeMany', {'ids': ['a']})])

    def test_browser_login(self):
        """PikPak 的登录窗口：在浏览器里授权；没给二维码时不留空白；没登录成写明原因、能重新开始"""
        import shiboken6

        from app import pan_ui
        waiting, opened = [], []
        eng = types.SimpleNamespace(call=lambda method, params, cb: waiting.append((method, cb)) or len(waiting))

        def answer(method, res, err=None):
            name, cb = waiting.pop()
            self.assertEqual(name, method)
            cb(res, err)
        desktop = types.SimpleNamespace(openUrl=lambda u: opened.append(u.toString()) or True)
        old, pan_ui.QDesktopServices = pan_ui.QDesktopServices, desktop
        self.addCleanup(setattr, pan_ui, 'QDesktopServices', old)
        dlg = pan_ui.QRLoginDialog(None, eng, 'pikpak')
        self.addCleanup(shiboken6.delete, dlg)
        dlg.show()          # 窗口关了以后不再理会查到的结果
        self.assertEqual((dlg.windowTitle(), dlg.open_btn.isEnabled()), ('登录 PikPak', False))
        page = 'https://example.com/auth?state=a%2Fb'
        answer('startQR', {'id': 'x', 'image': '', 'hint': '说明', 'link': page})
        self.assertEqual((dlg.open_btn.isEnabled(), dlg.img.isHidden(), dlg.or_scan.isHidden()), (True, True, True))
        dlg._open()
        self.assertEqual(opened, [page])
        dlg._poll()
        answer('pollQR', {'state': 'waiting'})
        self.assertIn('等你在浏览器里授权', dlg.status.text())
        self.assertTrue(dlg.refresh_btn.isHidden())
        dlg._poll()
        answer('pollQR', {'state': 'rejected', 'message': '授权页上的「管理文件」没有勾上'})
        self.assertEqual((dlg.status.text(), dlg.refresh_btn.isHidden(), dlg.open_btn.isEnabled()),
                         ('授权页上的「管理文件」没有勾上', False, False))
        dlg.start()
        answer('startQR', None, '连接不上')
        self.assertEqual((dlg.status.text(), dlg.refresh_btn.isHidden()), ('连不上：连接不上', False))
        dlg.start()
        gif = 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=='
        answer('startQR', {'id': 'y', 'image': gif, 'hint': '说明', 'link': page})
        self.assertEqual((dlg.img.isHidden(), dlg.or_scan.isHidden()), (False, False))
        dlg.timer.stop()
        dlg._poll()
        answer('pollQR', {'state': 'expired'})
        self.assertIn('失效', dlg.status.text())
        self.assertEqual(waiting, [])

    def test_same_colors_not_redrawn(self):
        """浅色时开关「纯黑」看不出变化：不把整个界面重画一遍（卡片多、电脑慢时要卡好几秒，#31）"""
        from app import theme
        self.addCleanup(theme.apply, self.app, 'light', oled=False)
        theme.apply(self.app, 'light', oled=False)
        drawn = []
        theme.signals.changed.connect(lambda: drawn.append(dict(theme.P)))
        theme.apply(self.app, oled=True)
        theme.apply(self.app, 'light')
        self.assertEqual(drawn, [])
        theme.apply(self.app, 'dark')           # 刚才开的「纯黑」记着，换成深色时用上
        self.assertEqual([p['bg'] for p in drawn], [theme.OLED['bg']])
        theme.apply(self.app, oled=False)
        self.assertEqual([p['bg'] for p in drawn], [theme.OLED['bg'], theme.DARK['bg']])


@needs('PySide6')
class PlainTitleTest(unittest.TestCase):
    def test_labels_and_tips(self):
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QTextDocument
        from PySide6.QtWidgets import QApplication
        from app.widgets import ElidedLabel
        from app.ui_kit import label
        app = QApplication.instance() or QApplication([])
        for value in ('<b>A & B</b>', '<img src="sample.invalid"> 日本語 & >', '<i>长标题</i>\n' + '标题A' * 300):
            for item in (ElidedLabel(value), label(value)):
                with self.subTest(value=value[:18], kind=type(item).__name__):
                    self.assertEqual(item.textFormat(), Qt.PlainText)
                    self.assertEqual(item.text().replace('\n', ' '), value.replace('\n', ' '))
                    if isinstance(item, ElidedLabel):
                        self.assertEqual(item.accessibleName(), value)
                        self.assertNotIn('<img', item.toolTip())
                        doc = QTextDocument()
                        doc.setHtml(item.toolTip())
                        self.assertEqual(doc.toPlainText(), value)
                        item.resize(40, 20)
                        self.assertFalse(item.grab().isNull())
        app.processEvents()


class LogSafeTest(unittest.TestCase):
    def test_quoted_fields(self):
        from app import logsafe
        for secret in ['"Access_Token" : "Xsample one"', "'sessionid' = 'Xsample two'",
                       'TOKEN="Xsample three"', 'token: "Xsample\nfour"', 'token : Xsample',
                       '{"nested":{"auth_token":"Xsample\\" stillXsample"}}',
                       r'{\"auth_token\":\"Xsample six\"}', "'Cookie': 'Xsample\nXsample'",
                       'Cookie: Xsample=x', 'Authorization: Bearer Xsample', "'passwd': 'Xsample five'"]:
            text = logsafe.redact('磁盘不足 ' + secret + '\n请检查目录')
            self.assertNotIn('Xsample', text)
            self.assertIn('磁盘不足', text)
            self.assertIn('请检查目录', text)
            self.assertEqual(logsafe.redact(text), text)

    def test_raw_and_escaped_tokens(self):
        from app import logsafe
        import json
        examples = ['https://example.invalid/?token=first' + sep + 'HIDDEN&num=1' for sep in (',', ']', '}')]
        examples.append(json.dumps(json.dumps({'token': 'first" HIDDEN', 'num': 1})))
        for text in examples:
            with self.subTest(text=text):
                safe = logsafe.redact(text)
                self.assertNotIn('HIDDEN', safe)
                self.assertIn('num', safe)
                self.assertEqual(logsafe.redact(safe), safe)

    def test_failure_saved_and_legacy(self):
        import tempfile
        from pathlib import Path
        from app import task_store
        from . import _TMP
        opt = core.QualityOption('label', 'tag', 'v', 'video')
        video = core.ParsedVideo('url', {}, 'title', '', 0, '', [opt])
        with tempfile.TemporaryDirectory(dir=_TMP) as d, patch.object(task_store, 'PATH', str(Path(d) / 'tasks.json')):
            task = core.DownloadTask(video, opt, d)
            manager = core.DownloadManager(lambda: None, lambda t: None, lambda *_: None)
            raw = '网络失败 "token": "Xsample"'
            with self.assertLogs(core._task_log, level='ERROR') as logs:
                manager._fail_task(task, error=raw, error_raw=raw, trace=raw)
            self.assertNotIn('Xsample', str(logs.output) + task.error + task.error_raw)
            task.error_raw = raw
            task_store.save([task])
            p = Path(task_store.PATH)
            text = p.read_text('utf8')
            self.assertNotIn('Xsample', text)
            p.write_text(text.replace('***', 'Xsample'), 'utf8')
            old, = task_store.load()
            self.assertNotIn('Xsample', old.error_raw + old.error)
            self.assertIn('网络失败', old.error)

    def test_redact(self):
        """日志是让用户复制给别人看的：登录信息、签名参数、用户名都要打码，别的照样看得清"""
        from app import logsafe
        s = logsafe.redact('https://pan.baidu.com/api/list?dir=/a&bdstoken=T0K&sekey=K%2Be&num=100 '
                           'https://x/y?st=S1&uniID=99&design=ok C:\\Users\\Somebody\\x Cookie: a=1; b=2')
        for secret in ('T0K', 'K%2Be', 'S1', '99', 'Somebody', 'a=1'):
            self.assertNotIn(secret, s)
        for keep in ('dir=/a', 'num=100', 'design=ok', 'bdstoken=***', '%USERPROFILE%'):
            self.assertIn(keep, s)


class HelpGuideTest(unittest.TestCase):
    """新手帮助（长期要求：每次改功能都要同步帮助，使用文档/新手帮助.md 里有同样一份）"""

    def test_current_folder_and_install_guidance(self):
        from app.config import SUBFOLDER_MODES
        doc = help_guide.markdown()
        self.assertFalse('「按平台分文件夹」' in doc, '旧设置名')
        self.assertIn('「自动分文件夹」', doc)
        self.assertIn('「' + SUBFOLDER_MODES['platform'].split('（')[0] + '」', doc)
        for unsafe in ('加入信任', '选继续安装就行', '仍要运行', '先卸载它再装'):
            self.assertFalse(unsafe in doc, unsafe)

    def test_doc_is_in_sync(self):
        import gen_help
        self.assertEqual(gen_help.read_doc(), help_guide.markdown(),
                         '使用文档/新手帮助.md 不是最新的：运行 .venv\\Scripts\\python.exe tools\\gen_help.py')

    def test_doc_contents_links(self):
        """开头的目录：每一条都能跳到下面的标题，没有两个标题撞在一起"""
        titles = [e['t'] for e in (*help_guide.USAGE, *help_guide.FAQ)] + ['用法', '常见问题', '新手帮助']
        anchors = [help_guide.anchor(t) for t in titles]
        self.assertEqual(len(anchors), len(set(anchors)))
        self.assertEqual(help_guide.anchor('YouTube 提示人机验证（not a bot）/ 要登录 / 只有 360p'),
                         'youtube-提示人机验证not-a-bot-要登录--只有-360p')       # 和 GitHub 生成的一样
        doc = help_guide.markdown()
        for t in titles[:-3]:
            self.assertIn(f'- [{t}](#{help_guide.anchor(t)})', doc)
            self.assertIn(f'\n### {t}\n', doc)

    def test_every_entry_has_text_and_both_ends_have_content(self):
        for entries in (help_guide.TOUR, help_guide.USAGE, help_guide.FAQ):
            for e in entries:
                self.assertTrue(e.get('t'), e)
                self.assertTrue(e.get('both') or e.get('pc') or e.get('phone'), e['t'])
                self.assertFalse(e.get('both') and (e.get('pc') or e.get('phone')), f'{e["t"]}：both 和 pc/phone 只能二选一')
        for platform in ('pc', 'phone'):
            self.assertEqual(len(help_guide.items(help_guide.TOUR, platform)), 4)
            self.assertGreater(len(help_guide.items(help_guide.USAGE, platform)), 10)
            self.assertGreater(len(help_guide.items(help_guide.FAQ, platform)), 10)
            data = json.loads(help_guide.as_json(platform))
            self.assertEqual(data['qq'], '1139904997')
            # 分组显示：一条不多、一条不少，最常遇到的在最前面
            shown = [tuple(e) for _title, entries in data['groups'] for e in entries]
            self.assertEqual(sorted(shown), sorted(help_guide.items(help_guide.USAGE + help_guide.FAQ, platform)))
            self.assertEqual([e[0] for e in data['groups'][0][1]], list(help_guide.TOP))

    def test_failed_cards_point_to_real_entries(self):
        """卡片上「看详细步骤」打开的那一条，电脑版、手机版都要有；手机版的字里不能出现电脑版才有的位置"""
        from app import explain as e
        for w, title in ((e.Why('要登录 TikTok 才能看', 'x', e.LOGIN, 'tiktok.com'), help_guide.LOGIN), (e.Why('这条推文里没有找到视频', 'x', '', 'x.com'), help_guide.X_VIDEO),
                         (e.Why('连不上 X', 'x', e.PROXY), help_guide.PROXY), (e.Why('网络连接失败', 'x'), help_guide.PROXY), (e.Why('没有解析出来', 'x'), help_guide.FAIL),
                         (e.Why('YouTube 拦住了当前的网络', 'x', e.LOGIN, 'youtube.com'), help_guide.YT_BOT), (e.Why('解析视频号', 'x', e.LOGIN, 'tencent.com'), help_guide.CHANNELS),
                         (e.Why('要登录 B站 才能看', 'x', e.LOGIN, 'bilibili.com'), help_guide.BILI), (e.Why('加了密', 'x', dead=True), '')):
            self.assertEqual(w.help, title, w)
            for platform in ('pc', 'phone'):
                self.assertTrue(not title or help_guide.find(title, platform), (title, platform))
        for entry in help_guide.TOUR + help_guide.USAGE + help_guide.FAQ:
            self.assertNotRegex(entry.get('phone') or '', '网络与登录|左下角头像菜单', entry['t'])
            self.assertNotRegex(entry.get('pc') or '', '网站登录信息|后台与网站登录|网盘与 Telegram', entry['t'])

    def test_search_matches_all_words(self):
        self.assertTrue(help_guide.matches('网盘下载很慢', '百度 **非会员** 限速', '百度 非会员'))
        self.assertFalse(help_guide.matches('网盘下载很慢', '百度非会员限速', '百度 夸克'))
        self.assertTrue(help_guide.matches('X 提示要登录', '', 'x'))
        self.assertTrue(help_guide.matches('任何标题', '正文', ''))


class QrImportTest(unittest.TestCase):
    """识别图片里的二维码（1-6）"""

    @needs('PySide6', 'zxingcpp', 'segno')
    def test_decode_generated_qr(self):
        import io

        import segno
        from PySide6.QtGui import QImage
        from app import qr_import
        buf = io.BytesIO()
        segno.make('https://pan.baidu.com/p/s/1AbCdEf?pwd=ab12', error='m').save(buf, kind='png', scale=6, border=4)
        img = QImage.fromData(buf.getvalue())
        self.assertFalse(img.isNull())
        texts = qr_import.decode_qimage(img)
        self.assertEqual(texts, ['https://pan.baidu.com/p/s/1AbCdEf?pwd=ab12'])
        text, msg, kind = qr_import.explain(texts)
        self.assertEqual(text, texts[0])
        self.assertEqual(kind, 'ok')
        self.assertTrue(core_pan_url(texts[0]))

    def test_explain_non_link_and_empty(self):
        from app import qr_import
        text, msg, kind = qr_import.explain(['WIFI:S:home;T:WPA;P:secret;;'])
        self.assertEqual(text, '')
        self.assertIn('不是链接', msg)
        text, msg, kind = qr_import.explain([])
        self.assertIn('没有找到二维码', msg)


@needs('PySide6')
class MirrorTargetTest(unittest.TestCase):
    def test_no_digest(self):
        from app import update_ui
        from unittest import mock
        page = 'https://example.org/notes'
        for mirror, digest, expected in [('setup', '', page), ('zip', '', page), ('zip', 'a' * 64, 'zip')]:
            with self.subTest(mirror=mirror, digest=bool(digest)), mock.patch.object(update_ui.QDesktopServices, 'openUrl') as show:
                rel = dict(page=page, digest='b' * 64 if mirror == 'zip' else digest, zip_digest=digest, mirror_zip='zip')
                d = types.SimpleNamespace(direct=False, mirror=mirror, rel=rel, _set_status=mock.Mock())
                update_ui.UpdateDialog._go_mirror(d)
                self.assertEqual(show.call_args.args[0].toString(), expected)


@needs('PySide6')
class PanSubmissionTest(unittest.TestCase):
    def window(self):
        import shiboken6
        from unittest.mock import Mock
        from app import pan, pan_ui
        win = pan_ui.PanMixin()
        win.pan = pan.Engine()
        self.addCleanup(shiboken6.delete, win.pan)
        win.pan._send = Mock(return_value=True)
        win.pan.alive = True
        win.pan_batches, win.pan_lines, win.pan_views, win._cloud_flags, win._pan_receipts = {}, {}, {}, {}, {}
        win.history = None
        win._pan_add_view, win._pan_refresh_views, win._refresh_status = Mock(), Mock(), Mock()
        win.notice = Mock()
        win.cloud_wanted, win.cloud_flag_batch = Mock(return_value=True), Mock()
        win.cloud_account = Mock(return_value='owner')
        win.pan.tasks_changed.connect(win._pan_on_tasks)
        return win

    def test_missed_receipt(self):
        from app import pan
        for provider, action in [('quark', '_expire'), ('telegram', 'cancel')]:
            with self.subTest(provider=provider, action=action):
                win = self.window()
                engine = win.pan
                engine._on_task_list([], '', 0)
                tasks = [dict(id=str(i), provider=provider, name=f'样本{i}', status=pan.PAUSED,
                              batchId='batch', batchSize=2) for i in range(2)]
                def done(result, error):
                    if not error:
                        win.pan_new_batch(None, provider, {}, '', '样本', '', result['added'])
                engine._callbacks[1] = done
                getattr(engine, action)(1)
                engine._dispatch(dict(event='tasks', data=dict(updated=tasks[:1])))
                self.assertFalse(win.pan_batches)
                engine._dispatch(dict(id=1, result=dict(added=tasks)))
                engine._dispatch(dict(event='tasks', data=dict(updated=tasks[1:])))
                self.assertEqual([sorted(b.task_ids) for b in win.pan_batches.values()], [['0', '1']])
                win.cloud_flag_batch.assert_not_called()
                # 过期或取消后又收到成功回信，刷新或重连都不应重复登记。
                engine._dispatch(dict(id=1, result=dict(added=tasks)))
                engine._on_task_list(tasks, '', 0)
                self.assertEqual(len(win.pan_batches), 1)
                win._pan_add_view.assert_called_once()
                win.cloud_flag_batch.assert_not_called()
                fresh = self.window()
                fresh.pan._on_task_list(tasks + [dict(id='old', status=pan.PAUSED)], '', 0)
                self.assertEqual([sorted(b.task_ids) for b in fresh.pan_batches.values()], [['0', '1']])

    def test_valid_reply_preserves_metadata(self):
        from app import history, pan
        for event_first in (False, True):
            with self.subTest(event_first=event_first):
                win = self.window()
                win.history = history.History(':memory:')
                self.addCleanup(win.history.conn.close)
                engine = win.pan
                engine._on_task_list([], '', 0)
                task = dict(id='a', provider='quark', status=pan.PAUSED, batchId='a', batchSize=1,
                            name='file', saveDir='out/sub')
                def done(result, error):
                    win.pan_new_batch(None, 'quark', dict(id='share', url='sample'), '', 'title', 'out', result['added'],
                                      owner='owner')
                engine._callbacks[1] = done
                reply = dict(id=1, result=dict(added=[task]))
                event = dict(event='tasks', data=dict(updated=[task]))
                for msg in ([event, reply] if event_first else [reply, event]):
                    engine._dispatch(msg)
                engine._dispatch(reply)
                b, = win.pan_batches.values()
                self.assertEqual((b.title, b.share_id, b.url, b.save_dir), ('title', 'share', 'sample', 'out'))
                saved, = win.history.batches()
                self.assertEqual((saved['title'], saved['share_id'], saved['url'], saved['save_dir']),
                                 ('title', 'share', 'sample', 'out'))
                win.cloud_flag_batch.assert_called_once_with(b.id)

    def test_removed_and_switched_account(self):
        from unittest.mock import Mock
        from app import pan
        win = self.window()
        win._pan_drop_views, win._pan_add_line = Mock(), Mock()
        win.pan._on_task_list([], '', 0)
        def sample(tid):
            return dict(id=tid, provider='quark', name='file', status=pan.PAUSED, batchId=tid, batchSize=1)
        a, b = sample('a'), sample('b')
        win.pan._dispatch(dict(event='tasks', data=dict(updated=[a])))
        old, = win.pan_batches.values()
        win.pan.call = lambda method, params, cb: cb({}, '')
        win.pan_clear_batch(old)
        win.pan._dispatch(dict(event='tasks', data=dict(updated=[b], removed=['a'])))
        current, = win.pan_batches.values()
        self.assertNotEqual(old.id, current.id)
        win.pan_new_batch(Mock(), 'quark', {}, '', 'late', 'late', [a], owner='owner')
        win._pan_add_line.assert_not_called()
        self.assertNotIn('a', win.pan.tasks)
        win.pan_new_batch(None, 'quark', {}, '', 'valid', 'out', [b], owner='another')
        self.assertEqual(current.title, 'valid')
        win.cloud_flag_batch.assert_not_called()

    def test_repeat_requires_explicit_choice(self):
        import shiboken6
        from unittest.mock import Mock
        from PySide6.QtCore import QObject
        from app import pan_ui, tg_ui
        for cls in (pan_ui.PanCard, tg_ui.TgCard):
            with self.subTest(card=cls.__name__):
                card = QObject()
                self.addCleanup(shiboken6.delete, card)
                card.download = types.MethodType(cls.download, card)
                card.win, card.engine = self.window(), Mock()
                card.session, card.provider, card.save_dir = 's', 'quark', 'out'
                card.adding, card.result, card.tree = False, {}, Mock()
                card._stage_blocked = False
                card.dl_btn, card.add_label, card._update_summary = Mock(), Mock(), Mock()
                card.picked = card.tree.picked = Mock(return_value=[dict(id='1', name='sample')])
                card.file_state = Mock(return_value='')
                card.tree.failed_preview_picked.return_value = card.tree.loading_partly_picked.return_value = False
                card.download()
                call = card.engine.call
                self.assertEqual(call.call_args.args[1]['repeatBatch'], '')
                with patch.object(pan_ui.ui, 'confirm', return_value=False):
                    call.call_args.args[2](dict(duplicate='original'), '')
                self.assertEqual(call.call_count, 1)
                card.download()
                with patch.object(pan_ui.ui, 'confirm', return_value=True):
                    call.call_args.args[2](dict(duplicate='original'), '')
                self.assertEqual(call.call_count, 3)
                self.assertEqual(call.call_args.args[1]['repeatBatch'], 'original')
                # 已经通过任务事件建卡，又手动移除，这时正常回信也不能重新标成排队。
                card.win.pan_new_batch, card.win.notify = Mock(return_value=None), Mock()
                card.link, card.pwd, card.res, card.list = {}, '', {}, None
                card.share_url, card.queued, card.checked = Mock(return_value=''), set(), {'1'}
                call.call_args.args[2](dict(added=[dict(id='late')]), '')
                self.assertFalse(card.queued)
                card.win.notify.assert_not_called()
