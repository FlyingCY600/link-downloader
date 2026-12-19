"""主窗口冒烟测试：不用屏幕，真的建一个主窗口（guikit.py 搭的台），每一页、每个弹窗、每个菜单、每种卡片都开一遍，能点的都点一遍再关。

为什么要有：界面代码里「方法改了名、函数搬走忘了带 import、属性写错」这类毛病，要点到那一下才报错，而且 Qt 会把错吞掉
（软件不崩，只是点了没反应）。拆 app/gui.py 之前先有这一份，搬丢了什么一跑就知道。

两道兜底：
- app/ 里每个弹窗类都要在 DIALOGS 里有一段真的打开它的步骤，新加了弹窗没登记 test_every_dialog_is_listed 会不过；
- 点不到的地方由 NameTest 管：代码里用到的每个 self.xxx、模块.xxx 真的要有。

只跑一部分：python -X utf8 tools/test_gui_smoke.py -k settings
看样子：设环境变量 VD_SHOTS=某个文件夹，看过的每一页、每个弹窗都存一张图。
"""
import ast
import collections
import contextlib
import dataclasses
import inspect
import json
import os
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

import guikit as kit
from testkit import BRIDGE, ROOT, needs

if kit.HAVE_QT:
    from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl
    from PySide6.QtGui import QDragEnterEvent, QDragMoveEvent, QDropEvent, QGuiApplication, QImage
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QAbstractSpinBox, QComboBox, QLineEdit, QSystemTrayIcon

    from app import (
        app_update, avatar, bili_dialog, bili_lists, bilibili, browser, cloud_help, collection, comment_ui, config, core, episode_dialog,
        explain, folder_dialog, gallery_ui, gdrive, gui, help_guide, help_ui, history, library_ui, login_check, login_ui, pan, pan_ui,
        search_panel, section_dialog, settings_dialog, site_login, tg_ui, ui, update_ui, widgets,
    )

WIN = ENGINE = None


def setUpModule():
    global WIN, ENGINE
    if kit.HAVE_QT:
        WIN, ENGINE = kit.start(), kit.ENGINE


# ------------------------------------------------------------ 每个弹窗怎么打开
DIALOGS = {}            # 弹窗类 → 打开它的那一段
REL = {'version': '99.0.0', 'published': '2030-01-01T00:00:00Z', 'size': 200 << 20, 'page': 'https://a/page', 'mirror': 'https://a/m',
       'mirror_zip': 'https://a/z', 'digest': 'sha256:' + '0' * 64, 'download': 'https://a/d', 'name': 'x.exe',
       'sections': [{'title': '新功能', 'items': ['一条 `代码` **粗体**', '又一条']}, {'title': '', 'items': []}]}      # 一个软件新版本


def opens(*names):
    """登记：下面这一段会把这几个弹窗真的打开一遍（每一段都成为 DialogTest 里的一个测试）"""
    def mark(fn):
        DIALOGS.update(dict.fromkeys(names, fn))
        return fn
    return mark


def token_of(row):
    return next(t for t, r in WIN.rows.items() if r is row)


@opens('avatar.AvatarEditor')
def open_avatar():
    kit.FILES[:] = [kit.picture()]

    def play(d):
        kit.hover(d.view)
        kit.wheel(d.view)
        kit.drag(d.slider, 30)
        kit.drag(d.view, 20, 10)
        for key in (Qt.Key_Left, Qt.Key_Plus, Qt.Key_Minus, Qt.Key_A):
            QTest.keyClick(d.view, key)
        d.view.rotate()
        kit.look(d, 'avatar')
        QTest.mouseDClick(d.view, Qt.LeftButton)
        d._other()
        kit.spin(least=10)
        d.accept()
    kit.step(WIN._change_avatar, (avatar.AvatarEditor, play))
    assert avatar.exists(), '头像没有存下来'
    WIN._open_settings('general')
    panel = WIN.settings_panel
    kit.look(panel)
    kit.step(panel._avatar_adjust, (avatar.AvatarEditor, lambda d: d.accept()))
    kit.FILES[:] = [__file__]                                   # 不是图片
    kit.step(panel._avatar_change, ui.Dialog)
    kit.step(panel._avatar_remove, (ui.Dialog, kit.agree))
    assert not avatar.exists(), '头像没有移除'
    panel.close_panel()


@opens('bili_dialog.BiliLoginDialog')
def open_bili_login():
    def play(d):
        for state in ('scanned', 'expired', 'error'):
            d._show_status(state, '')
        d._start()
        kit.spin(least=10)
    for long_term in (True, False):
        kit.step(lambda: WIN._bili_login(long_term), (bili_dialog.BiliLoginDialog, play))

    def scan(d):
        kit.BILI_QR[0] = bilibili.SUCCESS
        kit.spin(lambda: not kit.shown(d), why='扫码成功以后自己关掉')
    kit.step(lambda: WIN._bili_login(True), (bili_dialog.BiliLoginDialog, scan), loose=True)


@opens('cloud_help.CloudHelpDialog')
def open_cloud_help():
    kit.step(lambda: cloud_help.show_help(WIN, WIN.notify), (cloud_help.CloudHelpDialog, lambda d: kit.click_all(lambda: d, skip=('关闭',))))


@opens('comment_ui.CommentDialog')
def open_comment():
    progress = {'count': 10, 'count_goal': 100, 'main': 3, 'main_target': 10, 'main_total': 100, 'sub': 2, 'sub_target': 9,
                'media': 1, 'media_total': 4, 'wait': 0}

    def play(d):
        for cb in d.findChildren(QComboBox):
            kit.each_item(cb)
        d._start()
        kit.spin(lambda: d.done_info is not None, why='评论抓完')
        kit.look(d, 'comment-done')
        for stage in ('start', 'all', 'main', 'sub', 'media', 'export'):
            d._on_progress({**progress, 'stage': stage, 'wait': 5 if stage == 'sub' else 0})
        d._go()
        d._open_root()
        d._mid()
        d._on_failed('没有网络')
        kit.look(d, 'comment-failed')
        if d.yt:
            kit.step(d._edit_key, (folder_dialog.TextDialog, lambda t: (t.edit.setText('AIza'), t.accept())))
        d._show_done({'files': {}, 'out_dir': ''}, '上次抓过')
        d.running = True
        d._left()                       # 停止
        d.close()                       # 在后台继续
        d.running = False
        d.show()
    for url in (kit.VIDEO['webpage_url'], 'https://www.youtube.com/watch?v=dQw4w9WgXcQ'):
        kit.step(lambda: WIN.open_comments(url, '标题', 243000), (comment_ui.CommentDialog, play))
        kit.clean(url)


@opens('episode_dialog.EpisodeDialog')
def open_episodes():
    def play(d):
        d._set_all(True)
        d._invert()
        d._after_current()
        d._filter('第 3')
        d._filter('')
        d._toggle(d.list.item(2))
        if d.sources is not None:
            d._switch(1)
            kit.spin(lambda: d._loading is None, why='换了一个列表')
        d._set_all(True)
        kit.look(d, 'episodes')
        d._accept()
    parts = [{'title': f'P{i}', 'url': f'https://example.com/p{i}', 'group': f'第 {i // 3} 集', 'no': i // 3 + 1} for i in range(6)]
    cols = kit.collection_info(), kit.collection_info(sources=True), kit.collection_info(entries=parts, episodes=2, current=-1)
    with (mock.patch.object(bili_lists, 'switch', lambda col, key, proxy: [{'title': '别的', 'url': 'https://example.com/b1'}]),
          mock.patch.dict(kit.INFOS, {e['url'].rsplit('/', 1)[-1]: kit.VIDEO for col in cols for e in col['entries']}, b1=kit.VIDEO)):
        for col in cols:
            kit.step(lambda: WIN._choose_episodes(col), (episode_dialog.EpisodeDialog, play))
            kit.parsed()
            WIN._clear_results()
        row, = kit.parse('video')           # 粘贴的就是主页、收藏夹：先出一张列表卡片，再弹选集
        row.state = 'parsing'
        kit.step(lambda: WIN._on_expanded(token_of(row), kit.collection_info(sources=True)), episode_dialog.EpisodeDialog)
        assert row.state == 'list'
    d = episode_dialog.EpisodeDialog(cols[-1], (), WIN)
    d._group_clicked(d.list.item(0))
    assert len(d._checked()) == 3, '点组名要整组勾上'
    d.deleteLater()


@opens('folder_dialog.FolderDialog', 'folder_dialog.TextDialog')
def open_folder():
    old = kit.seed()

    def name(d):
        for b in kit.buttons(d)[2:6]:           # 换几个图标
            b.click()
        d.edit.setText('新分区')
        kit.look(d, 'folder-filled')
        d.accept()
    WIN._hide_section(old.section)
    kit.settle()

    def restore(d):
        kit.MENU.pick = 1                       # 第 0 项是说明文字
        d._restore_menu()
    kit.step(lambda: WIN._new_section(kind='video'), (folder_dialog.FolderDialog, restore))
    for kind in ('video', 'pan'):
        kit.step(lambda: WIN._new_section(kind=kind), (folder_dialog.FolderDialog, name))
    kit.step(lambda: WIN._edit_section(old.section), (folder_dialog.FolderDialog, name))

    def rename(d):
        d.edit.setText('新名字')
        d.accept()
    kit.step(lambda: WIN._rename_record(old.here), (folder_dialog.TextDialog, rename))
    kit.step(lambda: WIN._rename_parse(old.parses['video']), (folder_dialog.TextDialog, rename))
    kit.settle()
    assert WIN.history.record(old.here['id'])['title'] == '新名字'
    for s in WIN.history.sections():
        if s['name'] == '新分区':
            WIN.history.delete_section(s['id'])


@opens('gallery_ui.GalleryPicker', 'gallery_ui.ImagePreview')
def open_gallery():
    row, = kit.parse('gallery')

    def big(d):
        d.go(1)
        d.go(-1)
        d._toggle()
        kit.spin(least=10)
        for key in (Qt.Key_Right, Qt.Key_Left, Qt.Key_Space):
            QTest.keyClick(d, key)

    def pick(d):
        kit.spin(least=20)
        d._none()
        d._all()
        d._invert()
        d._flip(1)
        d._flip(2)
        tile = next(b for b in kit.buttons(d) if isinstance(b, gallery_ui._Tile))
        kit.step(lambda: QTest.mouseDClick(tile, Qt.LeftButton), (gallery_ui.ImagePreview, big))
        kit.look(d, 'gallery')
        d._confirm()
    kit.step(lambda: gallery_ui.open_picker(WIN, token_of(row)), (gallery_ui.GalleryPicker, pick))
    assert row.pick, '勾选的图片没有记下来'


@opens('help_ui.TourPanel')
def open_tour():
    def play(d):
        for i in range(len(d.pages)):
            d.go(i)
            kit.look(d, f'tour-{i}')
        d.prev.click()
    kit.step(lambda: help_ui.show_tour(WIN, force=True), (help_ui.TourPanel, play))
    for _group, entries in help_guide.groups('pc'):
        kit.step(lambda: WIN._show_help(entries[0][0]), ui.Dialog)


@opens('library_ui.DetailsDialog')
def open_details():
    old = kit.seed()

    def play(d):
        d.fill(kit.MEDIA)
        d._copy()
        for v in [v for v in d.findChildren(library_ui._Value) if v.isVisible()][:3]:
            kit.MENU.pick = 0
            v.contextMenuEvent(types.SimpleNamespace(globalPos=lambda: QPoint(0, 0)))
            v.setSelection(0, 1)
            QTest.keyClick(v, Qt.Key_C, Qt.ControlModifier)
            assert len(QGuiApplication.clipboard().text()) == 1, '选中的字没有复制出来'
    for h in (old.here, old.gone):
        kit.step(lambda: WIN._show_details(h), (library_ui.DetailsDialog, play))


@opens('login_ui.LoginDialog', 'ui.Dialog')
def open_login():
    url = 'https://www.youtube.com/watch?v=x'
    say = {state: login_check.Login('youtube.com', 'YouTube', state, '小明') for state in (login_check.OK, login_check.SAVED, login_check.BAD)}

    def finish(d):
        kit.spin(lambda: d.done_btn.isEnabled(), why='浏览器打开了')
        d._poll()                                       # 浏览器还开着
        kit.spin(lambda: not d._busy, why='看完浏览器在不在')
        d.done_btn.click()
        kit.spin(lambda: not kit.shown(d), why='读完登录信息')
    kit.step(lambda: WIN.login_for_url(url), (login_ui.LoginDialog, lambda d: d.cancel_btn.click()))
    kit.step(lambda: WIN.login_for_url(url), (login_ui.LoginDialog, finish), ui.Dialog)       # 没读到登录：再告诉一声
    with mock.patch.object(site_login, 'has_login', lambda *_: True), mock.patch.object(site_login, 'save', lambda *_: 1):
        for state, got in say.items():
            with mock.patch.object(login_check, 'check', lambda *_a, **_k: got):
                kit.step(lambda: WIN.login_for_url(url), (login_ui.LoginDialog, finish), *[ui.Dialog] * (state == login_check.BAD))
    with mock.patch.object(browser, 'available', lambda: False):
        kit.step(lambda: WIN.login_for_url(url), ui.Dialog)
    kit.step(lambda: WIN.login_for_url(kit.VIDEO['webpage_url']), bili_dialog.BiliLoginDialog)          # B站有自己的扫码登录


@opens('pan_ui.QRLoginDialog')
def open_pan_login():
    def token(d):
        d.edit.setText('x=1')
        d.accept()

    def play(d):
        kit.spin(lambda: d.qr_id, why='二维码来了')
        kit.look(d, 'pan-qr')
        for ENGINE.qr in ('scanned', 'expired'):
            d._poll()
            kit.spin(least=6)
        d.start()
        kit.spin(least=6)
        d._open()
        d._copy()
        kit.step(d._token, (folder_dialog.TextDialog, token))
    for provider in pan.LOGIN_PROVIDERS:
        kit.step(lambda: WIN.pan_login(provider), (pan_ui.QRLoginDialog, play))
        kit.clean(provider)
    # 因为没登录没下成的：登录好了自动接着下
    ENGINE.qr = 'confirmed'
    kit.pan_card()
    kit.pan_batch('failed', needLogin=True)
    kit.step(lambda: WIN.pan_login('quark'), (pan_ui.QRLoginDialog, lambda d: kit.spin(lambda: not kit.shown(d), why='扫码成功以后自己关掉')))
    assert 'resumeMany' in [m for m, _ in ENGINE.calls]


@opens('pan_ui.CaptchaDialog')
def open_captcha():
    def answer(d):
        d.edit.setText('abcd')
        d.accept()
    for i, act in enumerate((answer, lambda d: d._change(), None)):
        ENGINE.captchas = [ENGINE.captcha(f'c{i}')]
        kit.step(lambda: ENGINE.event('captcha', None), (pan_ui.CaptchaDialog, act), wait=0.3)
        ENGINE.captchas = []
    asked = [m for m, _ in ENGINE.calls if 'Captcha' in m and m != 'pendingCaptchas']
    assert asked == ['submitCaptcha', 'refreshCaptcha', 'cancelCaptcha'], asked


@opens('search_panel.SearchPanel')
def open_search():
    kit.seed()

    def play(d):
        for q in ('', '视频', '自己的', '没有这种东西'):
            d.edit.setText(q)
            d.refresh()
            kit.look(d, f'search-{q}')
        d.edit.setText('')
        d.refresh()
        for key in (Qt.Key_Down, Qt.Key_Up, Qt.Key_Return):
            QTest.keyClick(d.edit, key)
    kit.step(WIN._open_search, (search_panel.SearchPanel, play), loose=True)

    def make():                     # 搜出来的每一行都点一遍
        kit.reset()
        kit.seed()
        WIN._open_search()
        WIN.search_panel.edit.setText('视频')
        WIN.search_panel.refresh()
        return WIN.search_panel
    kit.click_all(make)


@opens('section_dialog.SectionDialog')
def open_section():
    row, = kit.parse('video')

    def play(d):
        d.start.setText('abc')
        assert not d.ok.isEnabled()
        d.start.setText('0:10')
        d.end.setText('0:30')
        d.precise_box.setChecked(True)
        kit.look(d, 'section')
        d._accept()
    for _ in range(2):              # 第二次：这一段已经在下载列表里了
        kit.step(lambda: WIN._download_section(token_of(row)), (section_dialog.SectionDialog, play))
        assert len(WIN.manager.tasks) == 1


@opens('settings_dialog.SettingsPanel')
def open_settings():
    kit.step(WIN._open_settings, settings_dialog.SettingsPanel)
    WIN._open_settings()
    QTest.mouseClick(WIN.settings_panel, Qt.LeftButton, pos=QPoint(2, 2))           # 点面板外面：关掉
    assert not kit.shown(WIN.settings_panel)


@opens('tg_ui.TgLoginDialog')
def open_tg_login():
    def play(d):
        kit.spin(least=6)
        d._mode('phone')
        d.phone.setText('+8613000000000')
        d._send_code()
        kit.spin(least=6)
        kit.look(d, 'tg-code')
        d._resend()
        kit.spin(least=6)
        d._apply({'stage': 'code', 'codeVia': 'sms', 'codeLen': 5, 'nextVia': ''})
        d.code.setText('12345')
        d._sign_in()
        kit.spin(least=6)
        kit.look(d, 'tg-password')
        d._apply({'stage': 'error', 'error': '出错了'})
        d._show_api()
        kit.look(d, 'tg-api')
        d._save_api()                               # 没填：提示一下
        d.api_id.setText('123')
        d.api_hash.setText('a' * 32)
        d._save_api()
        kit.spin(least=6)
        d._save_api(reset=True)
        kit.spin(least=6)
        d._mode('qr')
        d._restart()
        kit.spin(least=6)
        d._poll()
        kit.spin(least=6)

    def done(d):
        d._apply({'stage': 'password', 'hint': '提示'})
        d.pw.setText('x')
        d._password()
        kit.spin(lambda: not kit.shown(d), why='登录成功以后自己关掉')
    ENGINE.fails['tgOpen'] = '请先登录 Telegram'
    card = kit.tg_card()
    ENGINE.fails.clear()
    ENGINE.status = {**ENGINE.status, 'loggedIn': False, 'user': None}
    kit.step(WIN.tg_login, (tg_ui.TgLoginDialog, play))
    kit.step(WIN.tg_login, (tg_ui.TgLoginDialog, done))
    kit.spin(lambda: card.state == 'list', why='登录好了，频道自动重新打开')


@opens('tg_ui.TgPickerDialog')
def open_tg_picker():
    def play(d):
        kit.spin(lambda: d.tree.topLevelItemCount() == 5, why='对话列表来了')
        d._filter('对话 3')
        d._filter('')
        d.tree.topLevelItem(1).setCheckState(0, Qt.Checked)
        kit.look(d, 'tg-picker')
        d.accept()
    kit.step(WIN.tg_pick_channel, (tg_ui.TgPickerDialog, play))
    assert len(WIN.tg_cards) == 1
    kit.step(WIN.tg_pick_channel, (tg_ui.TgPickerDialog, lambda d: d._double(d.tree.topLevelItem(2), 0)))
    assert len(WIN.tg_cards) == 2
    ENGINE.fails['tgDialogs'] = '没有网络'
    kit.step(WIN.tg_pick_channel, tg_ui.TgPickerDialog)


@opens('update_ui.UpdateDialog')
def open_update():
    def play(d):
        d._go_mirror()
        d._download(REL, 'GitHub')
        d._on_progress(d._run, 0.5)
        kit.look(d, 'update-downloading', now=True)
        kit.spin(lambda: not d._busy, why='下不动')
        kit.look(d, 'update-failed')
        d._download(REL, '镜像')
        d._later()                      # 下载中：这个按钮是「取消」
    kit.step(lambda: WIN.show_update(REL), (update_ui.UpdateDialog, play))
    kit.step(lambda: WIN.show_update(REL), (update_ui.UpdateDialog, lambda d: d._go()))          # 免安装版：去网页下载
    kit.look(WIN, 'update-hint')
    kit.step(lambda: WIN.show_update(), (update_ui.UpdateDialog, lambda d: d.skip_btn.click()))
    assert WIN.settings.skip_app_version == '99.0.0'
    WIN.settings.skip_app_version = ''


@opens('widgets.CoverDialog')
def open_cover():
    row, = kit.parse('video')
    kit.spin(lambda: WIN.thumbs.has_raw(row.cover_url), why='封面下好')

    def play(d):
        next(b for b in kit.buttons(d) if b.text() == '复制图片').click()
        d._save()
    kit.step(lambda: WIN._preview_cover(token_of(row)), (widgets.CoverDialog, play))
    assert [n for n in os.listdir(kit.SAVE) if n.endswith('[封面].jpg')], '封面没有存下来'


# ------------------------------------------------------------ 测试
class SnapshotTextTest(unittest.TestCase):
    def test_temp_path_with_spaces(self):
        box = r'C:\测试 Temp [QA]\vd-test-a_b'
        with mock.patch.object(kit, 'BOX', box):
            self.assertEqual(kit._plain(r'C:\测试 T…A]\vd-test-a_b\下载\评论'), '<路径>')
            self.assertEqual(kit._plain(r'C:\测… Temp [QA]\vd-test-a_b\下载 [灰]'), '<路径> [灰]')
            details = box.replace('_', '_\u200b')
            self.assertEqual(kit._plain(f'{details} 下一步'), '<路径> 下一步')
            with mock.patch.object(kit, 'BOX', box + '_'):
                self.assertEqual(kit._plain(f'{details}_\u200b\\下载 下一步'), '<路径> 下一步')
            url = 'https:/\u200b/\u200bexample.com/\u200bpage'
            self.assertEqual(kit._plain(url), url)
            self.assertEqual(kit._plain(f'{box} {url}'), f'<路径> {url}')
            wrapped = box.replace('\\', '\\\u200b')
            self.assertEqual(kit._plain(f'位置 {wrapped}\\设置 下一步'), '位置 <路径> 下一步')
            self.assertEqual(kit._plain(rf'已存到 {box}\下载 打开文件夹'), '已存到 <路径> 打开文件夹')
            self.assertEqual(kit._plain(f'<b>{box}</b> 再试'), '<路径> 再试')
            self.assertEqual(kit._plain('c:/测试 Temp [QA]/vd-test-a_b/下载，继续'), '<路径>，继续')
            self.assertEqual(kit._plain(rf'{box}-other\下载'), r'<路径> Temp [QA]\vd-test-a_b-other\下载')
            self.assertEqual(kit._plain(r'D:\下载 打开 取消'), '<路径> 打开 取消')


@needs('PySide6')
class DialogTest(kit.Smoke):
    def test_every_dialog_is_listed(self):
        """app/ 里每个弹窗类（直接、间接继承 QDialog、ui.Overlay 的）都在 DIALOGS 里有一段真的打开它的步骤"""
        bases = {}
        for mod, tree in app_code().items():
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef):
                    bases[f'{mod}.{node.name}'] = {b.attr if isinstance(b, ast.Attribute) else getattr(b, 'id', '') for b in node.bases}
        found, names = set(), {'QDialog', 'Overlay'}
        while True:
            more = {full for full, b in bases.items() if b & names} - found
            if not more:
                break
            found |= more
            names |= {full.split('.')[1] for full in more}
        self.assertEqual(found - {'ui.Overlay'}, set(DIALOGS))


def _dialog_test(fn):
    def test(self):
        kit.SEEN.clear()
        fn()
        self.assertEqual({n for n, f in DIALOGS.items() if f is fn} - kit.SEEN, set(), '登记了，但是没有真的打开')
    return test


for _fn in dict.fromkeys(DIALOGS.values()):
    setattr(DialogTest, 'test_' + _fn.__name__, _dialog_test(_fn))


@needs('PySide6')
class PageTest(kit.Smoke):
    def test_pages(self):
        """四个页面各开一遍，再用「后退 / 前进」（快捷键、鼠标侧键）走回来"""
        kit.seed()
        self.assertEqual(set(WIN.pages), {'parse', 'tasks', 'history', 'log'})
        for page in WIN.pages:
            with self.subTest(page):
                WIN._go(page)
                kit.settle()
                self.assertEqual(WIN.page, page)
                kit.look(WIN, f'page-{page}')
                kit.clean(page)
        for go, page in (lambda: WIN.nav_step(-1), 'history'), (lambda: WIN.nav_step(1), 'log'), \
                (lambda: QTest.mouseClick(WIN.sidebar, Qt.BackButton), 'history'):
            go()
            self.assertEqual(WIN.page, page)

    def test_click_around(self):
        """侧边栏、每一页上能点的都点一遍（历史里有记录、下载页有任务的时候）"""
        def expand():
            for s in WIN.history.sections():
                if s['count']:
                    WIN._toggle_section(s['id'])

        def grid():
            WIN._show_downloads_here()
            WIN._set_library_view('grid')
        nothing = lambda: None      # noqa: E731
        for what, page, then in (('侧边栏', 'history', expand), ('首页', 'parse', nothing), ('下载页', 'tasks', nothing), ('日志', 'log', nothing),
                                 ('解析过的', 'history', nothing), ('下载过的', 'history', WIN._show_downloads_here), ('大封面', 'history', grid)):
            def make():
                kit.reset()
                kit.seed(more=8 if what == '侧边栏' else 0)
                kit.download(core.DONE, filepath=kit.saved_file())
                kit.pan_batch('completed')
                WIN._go(page)
                then()
                kit.settle()
                for cls in (gui.HistoryRow, gui.ParseRow):
                    for row in WIN.pages['history'].findChildren(cls):
                        row.ops.show()          # 鼠标移上去才出来的那几个按钮
                return WIN.sidebar if what == '侧边栏' else WIN.pages[page]
            with self.subTest(what):
                kit.click_all(make)

    def test_history_batch(self):
        kit.seed()
        WIN._go('history')
        WIN._filter_kind(None)
        kit.settle()
        rows = WIN.pages['history'].findChildren(gui.ParseRow)
        self.assertEqual(len(rows), 2)
        with mock.patch.object(WIN, '_submit_text') as old:
            for r in rows:
                QTest.mouseClick(r, Qt.LeftButton)
            self.assertEqual(old.call_count, 2)
        WIN.hist_pick.click()
        self.assertFalse(WIN.hist_send.isEnabled())
        for r in reversed(rows):
            QTest.mouseClick(r, Qt.LeftButton)
        self.assertTrue(WIN.hist_send.isEnabled())
        self.assertTrue(WIN.hist_clear_btn.isHidden())
        with mock.patch.object(WIN, '_submit_text') as send:
            WIN.hist_send.click()
            WIN.hist_send.click()
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args.args[0].splitlines(), [r.rec['url'] for r in rows])
            send.call_args.args[1]((0, 2))
        WIN._go('history')
        kit.settle()
        WIN.hist_pick.click()
        WIN.pages['history'].findChildren(gui.ParseRow)[0].pick.click()
        WIN._filter_kind('video')
        kit.settle()
        self.assertFalse(WIN.hist_send.isEnabled())
        self.assertFalse(WIN.hist_picking)
        WIN._show_downloads_here()
        kit.settle()
        self.assertTrue(WIN.hist_pick.isHidden())

    def test_history_mixed_append(self):
        kit.seed()
        previous, = kit.parse('video')
        WIN._new_parse()
        for i, url in enumerate(('bad', 'https://example.com/page', 'https://example.com/page')):
            WIN.history.add_parse('video', f'same{i}', '同名', '测试', '', url)
        WIN._go('history')
        WIN._filter_kind(None)
        kit.settle()
        WIN.hist_pick.click()
        for row in WIN.hist_rows:
            if row.rec['kind'] == 'pan' or row.rec['title'] == '同名':
                row.pick.click()
        pending = WIN._new_row('https://example.com/pending')
        WIN.rows[pending].state = 'parsing'
        with mock.patch.object(WIN, '_go', wraps=WIN._go) as nav, mock.patch.object(WIN, 'notify') as messages:
            WIN.hist_send.click()
            WIN.hist_send.click()
            kit.spin(lambda: not WIN.hist_submitting)
            kit.settle()
            self.assertIn(previous.token, WIN.rows)
            self.assertIn(pending, WIN.rows)
            self.assertEqual(len(WIN.pan_cards), 1)
            self.assertEqual(sum(r.url == 'https://example.com/page' for r in WIN.rows.values()), 1)
            self.assertEqual([c.args for c in nav.call_args_list], [('parse',)])
            self.assertTrue(any('未识别 1' in c.args[0] and '重复或已有 1' in c.args[0] for c in messages.call_args_list))
            self.assertFalse(WIN.task_views)

    def test_history_late_reply(self):
        kit.seed()
        WIN._go('history')
        kit.settle()
        bg, replies = WIN._bg, []

        def hold(work, done=None, what=''):
            if what == '读取历史记录':
                replies.append((done, work()))
            else:
                return bg(work, done, what)

        with mock.patch.object(WIN, '_bg', hold):
            for first, last, mode in ((2, 3, 'downloads'), (3, 0, 'parses')):
                WIN.hist_filters.itemAt(first).widget().click()
                WIN.hist_filters.itemAt(last).widget().click()
                self.assertEqual(len(replies), 2)
                with mock.patch.object(WIN, '_apply_history', wraps=WIN._apply_history) as apply:
                    for done, result in reversed(replies):
                        done(result)
                    apply.assert_called_once_with(replies[-1][1])
                self.assertEqual(WIN.hist_mode, mode)
                replies.clear()
            # 点击遍历每次都重置窗口。上次的下载记录可能在重置后才送到。
            WIN._show_downloads_here()
            done, result = replies[-1]
            self.assertTrue(result['recs'])
            kit.reset()
            self.assertEqual(WIN.hist_mode, 'parses')
            with mock.patch.object(WIN, '_apply_history') as apply:
                done(result)
                apply.assert_not_called()
        kit.settle()

    def test_history_views(self):
        old = kit.seed(more=80)
        WIN._go('history')
        for what, how in (('全部', lambda: WIN._filter_kind(None)), ('视频', lambda: WIN._filter_kind('video')),
                          ('网盘', lambda: WIN._filter_kind('pan')), ('下载好的', WIN._show_downloads_here),
                          ('更多', WIN._more_history), ('画面墙', lambda: WIN._set_library_view('grid')), ('更多画面', WIN._more_history),
                          ('搜索', lambda: WIN._filter_history('旧')), ('列表', lambda: WIN._set_library_view('list')),
                          ('下载过的', WIN._show_downloads), ('分区', lambda: WIN._show_section(old.section['id'])),
                          ('分区里的下载', WIN._show_downloads_here), ('不看分区', lambda: WIN._filter_history(None))):
            with self.subTest(what):
                how()
                kit.settle()
                kit.spin(least=10)
                kit.look(WIN, f'history-{what}')
                area = WIN.hist_scroll
                for how in (lambda: kit.wheel(area.viewport()), lambda: kit.wheel(area.viewport(), 0, -30),
                            lambda: kit.drag(area.overlay, 0, 40), lambda: kit.drag(area.overlay, 0, -40)):
                    how()
                    kit.spin(least=6)
                kit.clean(what)
        for mode in ('downloads', 'parses'):            # 清空：问一声；取消的还在，确定的没了
            with self.subTest('清空', mode=mode):
                kit.seed()
                WIN._filter_kind(None) if mode == 'parses' else WIN._show_downloads()
                kit.settle()
                self.assertTrue(left(mode))
                kit.step(WIN._clear_history, ui.Dialog)
                self.assertTrue(left(mode))
                kit.step(WIN._clear_history, (ui.Dialog, kit.agree))
                self.assertFalse(left(mode))

    def test_settings_pages(self):
        """设置每一页：每个开关、下拉框、数字、按钮都动一遍，动完恢复原样"""
        keep = dataclasses.asdict(WIN.settings)
        WIN._open_settings()
        panel = WIN.settings_panel
        self.addCleanup(lambda: kit.shown(panel) and panel.close_panel())

        def make(key):
            if not kit.shown(panel):                    # 「再看一遍新手引导」会把设置关掉
                WIN._open_settings(key)
            panel.show_page(key)
            kit.spin(least=6)
            return panel.pages[key]
        for key, *_ in panel._page_list:
            with self.subTest(key):
                page = make(key)
                kit.look(panel, f'settings-{key}')
                kit.clean(key)
                for cb in page.findChildren(QComboBox):
                    kit.step(lambda: kit.each_item(cb), loose=True)
                    kit.clean(f'下拉框 {[cb.itemText(i) for i in range(cb.count())][:4]}')
                for sp in page.findChildren(QAbstractSpinBox):
                    sp.stepUp()
                    sp.stepDown()
                    kit.spin()
                for ed in page.findChildren(QLineEdit):
                    if not isinstance(ed.parent(), (QComboBox, QAbstractSpinBox)):
                        was = ed.text()
                        for text in ('abc', was):
                            ed.setText(text)
                            ed.editingFinished.emit()
                            kit.spin(least=45)          # 帮助页边打字边搜，停 150 毫秒才开始搜
                            kit.look(panel)
                kit.clean('数字、输入框')
                # 不点的：「检查并更新」要跑 pip（test_settings_core 里单独测）；退出登录 test_settings_accounts 里测
                kit.click_all(lambda: make(key), skip=('检查并更新',))
        for name, value in keep.items():
            setattr(WIN.settings, name, value)
        WIN._save_settings()

    def test_settings_accounts(self):
        """设置里的账号：网站、网盘、Telegram、B站、谷歌云盘各种登录状态都显示一遍，重新登录、退出登录都点一遍"""
        site = site_login.listed()[0]
        said = [login_check.Login(site.key, site.name, s, '小明') for s in (login_check.OK, login_check.BAD, login_check.SAVED)]
        said.append(dataclasses.replace(said[-1], offline=True))
        gone = []
        with (mock.patch.object(site_login, 'status', lambda: {site.key: {'browser': 'Edge'}}),
              mock.patch.object(site_login, 'logout', gone.append),
              mock.patch.object(login_check, 'check_all', lambda keys, _s, _saved, _force, _log, got: [got(x) for x in said])):
            WIN._open_settings('network')
            panel = WIN.settings_panel
            self.addCleanup(panel.close_panel)
            kit.spin(least=10)
            panel._recheck_logins()
            kit.spin(least=10)
            for x in said:
                panel._show_site(x)
                kit.look(panel, f'site-{x.state}')
            kit.click_all(panel.sites_box.parentWidget, skip=('退出登录', '浏览'))
            kit.step(lambda: panel._site_logout(site), (ui.Dialog, kit.agree))
            kit.spin(lambda: gone, why='退出网站登录')
            panel.site_other.setText('https://www.example.com/x')
            kit.step(panel._site_other, login_ui.LoginDialog)
        for account in (ENGINE.account('baidu'), {**ENGINE.account('baidu'), 'expired': True},
                        {**ENGINE.account('baidu'), 'expiresAt': int(time.time()) + 9999}, ENGINE.account('baidu', False)):
            panel._show_pan_account(account)
            panel._show_pan_account(account, offline=True)
            kit.look(panel, 'pan-account')
        for info in ({'name': '小明', 'vip': True}, {'name': '', 'expired': True}, None):
            WIN.bili_account = info
            panel.refresh_account()
            kit.look(panel, 'bili-account')
        kit.step(WIN.tg_logout, (ui.Dialog, kit.agree))
        self.assertIn(('tgLogout', {}), ENGINE.calls)
        kit.clean('账号')
        panel.show_page('cloud')
        key = os.path.join(kit.BOX, 'client_secret.json')
        with open(key, 'w', encoding='utf-8') as f:
            json.dump({'installed': {'client_id': 'x', 'client_secret': 'y'}}, f)
        kit.FILES[:] = [__file__]
        kit.step(panel._cloud_import, ui.Dialog)                # 不是密钥文件
        with mock.patch.object(gdrive, 'CLIENT_PATH', os.path.join(kit.BOX, 'client.json')), kit.cloud_on('running'):
            kit.FILES[:] = [key]
            with mock.patch.object(gdrive, 'Auth', lambda _s: WIN.cloud_drive.auth):
                panel._cloud_import()
            panel._cloud_login_clicked()                        # 换了密钥：重新连接
            kit.spin(lambda: WIN.cloud_drive.auth.logged_in and panel.cloud_btn.text() == '断开', why='连上谷歌云盘')
            kit.look(panel, 'cloud-on')
            kit.step(panel._cloud_login_clicked, (ui.Dialog, kit.agree))
            self.assertFalse(WIN.cloud_drive.auth.logged_in)

    def test_settings_core(self):
        """设置里的解析内核、YouTube 组件、软件更新：每种结果都显示一遍"""
        WIN._open_settings('core')
        panel = WIN.settings_panel
        self.addCleanup(panel.close_panel)
        for code, out in ((0, 'Successfully installed yt-dlp-2099.1.1'), (0, '没有新的'), (1, '没有网络')):
            panel._proc = types.SimpleNamespace(readAll=lambda: out.encode())
            panel._update_done(code, None)
            kit.look(panel, 'core')
        for result in ((True, '1', '2', True, ''), (True, '1', '1', False, ''), (False, '', '', False, '没有网络')):
            panel._frozen_update_done(*result)
            kit.look(panel, 'core')
        for ver in ('', '2.0.0'):
            with mock.patch('app.runtime_update.installed_version', lambda: ver):
                panel._refresh_deno()
                panel._deno_clicked()
                kit.spin(lambda: panel.deno_btn.isEnabled(), why='YouTube 组件查完')
        with mock.patch.object(app_update, 'check', lambda *_a, **_k: REL):
            kit.step(panel._check_app, update_ui.UpdateDialog)
            kit.step(panel._check_app, update_ui.UpdateDialog)          # 查到了：按钮变成「查看更新」
            WIN._check_app_update()
            kit.spin(lambda: WIN.update_hint.isVisible(), why='左下角提示新版本')
        WIN._app_rel = None
        WIN.update_hint.hide()
        with mock.patch('app.core_update.reset_frozen', lambda: None):
            panel._reset_core()
        WIN._core_new, WIN._core_pending, WIN._core_latest = '', False, False

    def test_import_legacy(self):
        """设置 → 关于 → 导入旧版数据：选错文件夹要说，选对了先问一声，问完先放在一边（重开软件才生效）"""
        WIN._open_settings('about')
        panel = WIN.settings_panel
        self.addCleanup(panel.close_panel)
        old = os.path.join(kit.BOX, '旧版')
        os.makedirs(old, exist_ok=True)
        kit.FILES[:] = [old]
        kit.step(panel._import_legacy, ui.Dialog)
        with open(os.path.join(old, 'config.json'), 'w', encoding='utf-8') as f:
            f.write('{}')
        kit.step(panel._import_legacy, (ui.Dialog, kit.agree), ui.Dialog)            # 第二次问「现在退出吗」：先不退
        self.assertEqual(os.listdir(config.PENDING), ['config.json'])
        os.remove(os.path.join(config.PENDING, 'config.json'))
        os.rmdir(config.PENDING)


def left(mode):
    """历史里还有几条：'downloads' 下载过的，'parses' 解析过的"""
    return WIN.history.count() if mode == 'downloads' else WIN.history.parse_count()


@needs('PySide6')
class MenuTest(kit.Smoke):
    """每个菜单的每一项都点一遍"""

    def test_account_menu(self):
        for info in (None, {'name': '小明', 'vip': True, 'vip_label': '年度大会员', 'expired': False}):
            def show():
                WIN._on_bili_status(info)
                WIN._account_menu_closed = 0
                WIN._account_menu()
            with self.subTest(info):
                kit.menu(show, skip=('退出程序',), wait=0.2)         # 退出在 QuitTest 里测
        WIN._on_bili_status({'name': '小明', 'expired': True})
        kit.step(WIN._bili_clicked, loose=True)
        WIN._on_bili_status(None)

    def test_sidebar_menus(self):
        make = {
            '视频记录': lambda old: WIN._item_menu(old.here, QPoint()), '文件不在的记录': lambda old: WIN._item_menu(old.gone, QPoint()),
            '视频解析记录': lambda old: WIN._parse_menu(old.parses['video'], QPoint()),
            '网盘解析记录': lambda old: WIN._parse_menu(old.parses['pan'], QPoint()),
            '自己的分区': lambda old: WIN._section_menu(old.section, QPoint()),
            '自带的分区': lambda old: WIN._section_menu(next(s for s in WIN.history.sections() if s['id'] != old.section['id']), QPoint()),
            '视频标题': lambda _: WIN._side_header_menu('video', QPoint()), '网盘标题': lambda _: WIN._side_header_menu('pan', QPoint())}
        for what, show in make.items():
            with self.subTest(what):
                kit.menu(lambda: show(kit.seed()))
        for s in WIN.history.sections():            # 「从侧边栏移除」点过了：放回来
            WIN.history.set_section_hidden(s['id'], False)

    def test_composer_menus(self):
        def folder_menu():
            # 每次点完移除或清空，下一轮仍要能点同一份菜单。
            WIN.settings.recent_dirs = [kit.SAVE]
            WIN._folder_menu()

        def plus():
            QGuiApplication.clipboard().setText('https://example.com/page')
            WIN._plus_menu()
        for what, show in (('清晰度', WIN._preset_menu), ('保存位置', folder_menu), ('加号', plus)):
            with self.subTest(what):
                kit.FILES[:] = [kit.SAVE] if what == '保存位置' else []
                kit.menu(show)
        WIN._set_preset('best')
        WIN._set_dir(kit.SAVE)

    def test_result_menus(self):
        def error():
            row, = kit.parse('video')
            kit.fail(row)
            return row
        for what, make in (('视频', lambda: kit.parse('video')[0]), ('图文', lambda: kit.parse('gallery')[0]),
                           ('直播', lambda: kit.parse('live')[0]), ('没解析成功', error), ('列表', kit.list_row)):
            with self.subTest(what):
                def show():
                    kit.reset()
                    row = make()
                    if row.cover_url:
                        kit.spin(lambda: WIN.thumbs.has_raw(row.cover_url), why='封面下好')
                    WIN._result_menu(token_of(row), QPoint())
                kit.menu(show)

    def test_task_menus(self):
        for what, make in kit.task_states():
            for cloud in (None, 'failed') if what.startswith('下好') else (None,):
                with self.subTest(what, cloud=cloud), kit.cloud_on(cloud) if cloud else contextlib.nullcontext():
                    def show():
                        kit.reset()
                        WIN._task_menu(make(), QPoint())
                    kit.menu(show)

    def test_pan_menus(self):
        def card_menu():
            kit.reset()
            kit.pan_card()._menu(QPoint())

        def folder_menu():
            kit.reset()
            kit.FILES[:] = [kit.SAVE]
            WIN.settings.recent_dirs = [kit.SAVE]
            kit.pan_card()._folder_menu()
        for show in (card_menu, folder_menu):
            with self.subTest(show.__name__):
                kit.menu(show)
        for status, cloud in (('running', None), ('paused', None), ('failed', None), ('completed', None), ('completed', 'failed')):
            with self.subTest(status, cloud=cloud), kit.cloud_on(cloud) if cloud else contextlib.nullcontext() as up:
                def batch_menu():
                    kit.reset()
                    WIN.pan_batch_menu(kit.pan_batch(status, filePath=kit.saved_file()), QPoint())
                self.assertEqual('重试上传到云盘' in kit.menu(batch_menu), bool(up and up.retried))

    def test_telegram_menus(self):
        def card_menu():
            kit.reset()
            kit.tg_card()._menu(QPoint())

        def folder_menu():
            kit.reset()
            kit.FILES[:] = [kit.SAVE]
            WIN.settings.recent_dirs = [kit.SAVE]
            kit.tg_card()._folder_menu()

        def row_menu():
            kit.reset()
            files = kit.tg_card().list
            files._menu(files.visualItemRect(files.topLevelItem(0)).center())
        for show in (card_menu, folder_menu, row_menu):
            with self.subTest(show.__name__):
                kit.menu(show)


@needs('PySide6')
class CardTest(kit.Smoke):
    def check(self, what, make, skip=()):
        """make() 造出一张卡片：画一遍，再把上面能点的都点一遍"""
        looked = []

        def fresh():
            kit.reset()
            card = make()
            if not looked:
                looked.append(kit.look(WIN, f'card-{what}'))
                kit.clean(what)
            return card
        kit.click_all(fresh, skip)

    def test_narrow_result_height(self):
        """长标题、换行标签和失败原因不能被下载栏和操作按钮盖住。"""
        from PySide6.QtWidgets import QPushButton
        old = WIN.size()
        self.addCleanup(WIN.resize, old)
        WIN.resize(980, 700)
        video, gallery, page = kit.parse('video', 'gallery', 'page')
        video.video.title = '很长的标题' * 40
        video.video.collection = kit.collection_info(entries=None)
        WIN._render_result(video)
        kit.settle()
        WIN._show_badge(video.token, [dict(exists=True, quality='1080p 弹幕版 ' * 12, ts=1, filepath='test')])
        with mock.patch.object(WIN, '_core_new', '2099.01.01'):
            kit.fail(page, explain.MAYBE, outdated=True)
            page.why = explain.Why('加载失败', '请检查网络连接并稍后重试。' * 26, explain.MAYBE, 'x.com')
            WIN._render_result(page)
            cards = (video.card, gallery.card, page.card)
            for width in (None, 560, 820, 560):
                if width:
                    for card in cards:
                        card.setFixedWidth(width)
                kit.spin(least=12)
                if not width:
                    self.assertLessEqual(page.card.width(), WIN.res_scroll.viewport().width())
                self.assertFalse(any(a.geometry().intersects(b.geometry()) for a in cards for b in cards if a is not b))
                for row in (video, gallery, page):
                    with self.subTest(width=width, url=row.url):
                        body = row.card.body
                        self.assertGreaterEqual(body.height(), body.layout().totalHeightForWidth(body.width()))
                buttons = page.card.body.findChildren(QPushButton)
                self.assertGreaterEqual(len(buttons), 5)
                for btn in buttons:
                    with self.subTest(width=width, button=btn.text()):
                        self.assertGreaterEqual(btn.width(), btn.sizeHint().width())

    def test_result_cards(self):
        """解析结果：视频、图文、直播、普通网页、带合集的、列表"""
        more = {'series': {**kit.VIDEO, 'id': 's', 'collection': kit.collection_info()},
                'lazy': {**kit.VIDEO, 'id': 'z', 'collection': kit.collection_info(entries=None, current=-1)}}
        with (mock.patch.dict(kit.INFOS, more),
              mock.patch.object(collection, 'load_lazy', lambda col, _flat: col.update(entries=kit.collection_info()['entries']))):
            for key in kit.INFOS:
                def make():
                    row, = kit.parse(key)
                    self.assertEqual(row.state, 'ok')
                    return row.card
                with self.subTest(key):
                    self.check(key, make)
                    row, = kit.parse(key)
                    kit.each_item(row.combo)

        def parsing():
            row, = kit.parse('video')
            row.state = 'parsing'
            WIN._render_result(row)
            WIN.bridge.parse_status.emit(token_of(row), '正在重试')
            self.assertEqual(row.status_label.text(), '正在重试')
            return row.card
        for what, make in (('列表', lambda: kit.list_row().card), ('正在解析', parsing)):
            with self.subTest(what):
                self.check(what, make)

    def test_presets(self):
        """输入框下面选的清晰度：已经解析好的卡片跟着换"""
        row, = kit.parse('video')
        for preset, want in (('1080', 1080), ('720', 720), ('480', 480), ('360', 360), ('best', 1080)):
            WIN._set_preset(preset)
            self.assertEqual(row.combo.currentData().res, want, preset)
        for preset in ('audio', 'mp3'):
            WIN._set_preset(preset)
            self.assertEqual(row.combo.currentData().kind, 'audio', preset)
        WIN._set_preset('best')

    def test_failed_cards(self):
        with mock.patch.object(gui.MainWindow, '_update_core_and_retry', lambda self: None):            # 真的会去跑 pip
            for act in ('', explain.PROXY, explain.LOGIN, explain.AGAIN, explain.MAYBE):
                for dead, outdated in ((False, False), (True, False), (False, True)):
                    def make():
                        WIN._core_new = '2099.01.01' if outdated else ''
                        row, = kit.parse('video')
                        kit.fail(row, act, dead=dead, outdated=outdated)
                        return row.card
                    with self.subTest(act=act, dead=dead, outdated=outdated):
                        self.check(f'error-{act}', make)
        WIN._core_new = ''
        row, = kit.parse('video')
        kit.fail(row, explain.LOGIN)
        with mock.patch.object(login_ui, 'login', lambda *_: True):             # 登录好了：自动重新解析
            WIN._login_for_row(token_of(row))
        kit.parsed()
        self.assertEqual(row.state, 'ok')

    def test_parse_failure(self):
        """真的走一遍「解析失败」：卡片上说清楚，日志里有原文；再「重试失败的」"""
        with mock.patch.object(explain, 'SNIFF', '不转去网页里找'):
            with kit.expect('解析失败'):
                kit.parse('gone1', 'gone2')
            self.assertEqual([r.state for r in WIN.rows.values()], ['error', 'error'])
            kit.look(WIN, 'parse-failed')
            with kit.expect('解析失败'):
                WIN._retry_failed()
                kit.parsed()

    def test_sniff_cards(self):
        """没有解析器的网站：转去网页里找"""
        found = [kit.resource('a'), kit.resource('b', small=True), kit.resource('c', protected=True),
                 kit.resource('d', kind='file', size=5 << 20, heights=[720], duration=3700)]
        nothing = explain.Why('没有找到视频', '怎么办', explain.MAYBE, 'abc.com')
        with mock.patch.object(explain, 'nothing_found', lambda *_a, **_k: nothing), mock.patch.dict(kit.INFOS, {'a.m3u8': kit.VIDEO, 'd.m3u8': kit.VIDEO}):
            for what, sniffed in (('网页源码里就有', {'static': found}), ('后台打开网页才有', {'dynamic': found}), ('一个都没有', {})):
                def make():
                    kit.SNIFFED.update(sniffed)
                    card = WIN.sniff_start('https://abc.com/v/1')
                    kit.spin(lambda: card.state in ('stopped', 'failed'), why='找完')
                    return card
                with self.subTest(what):
                    self.check(what, make)
                    kit.parsed()
                    card = make()
                    for state in ('starting', 'running', 'stopped'):
                        card.set_state(state)
                        kit.look(WIN, f'sniff-{what}-{state}')
                    ui.tip_signals.changed.emit(True)
                    card.set_state('starting')
                    card.stop_btn.click()
                    self.assertEqual(card.state, 'stopped')

    def test_sniff_prompt(self):
        def fill(d):
            d.findChild(QLineEdit).setText('https://abc.com/v/1')
            next(b for b in kit.buttons(d) if b.text() == '查找视频').click()
        kit.step(WIN.sniff_prompt, (ui.Dialog, fill))
        card, = WIN.sniff_cards
        kit.spin(lambda: card.state in ('stopped', 'failed'), why='找完')

    def test_task_cards(self):
        """下载任务每种状态的样子，上面的按钮都点一遍，双击也试一下"""
        for what, task in kit.task_states():
            def make():
                t = task()
                WIN._go('tasks')
                kit.spin(least=4)
                view = WIN.task_views[t.id]
                view.refresh(force=True)
                return view
            with self.subTest(what):
                self.check(f'task-{what}', make)
        kit.reset()
        for _what, make in kit.task_states():
            make()
        for how in (WIN._pause_all, WIN._resume_all, WIN._clear_finished):
            kit.step(how, loose=True)
            kit.clean(how.__name__)

    def test_direct_copy(self):
        from app.core import direct_media
        from app import results_page
        with mock.patch.dict(kit.INFOS, {'second': dict(kit.VIDEO, id='two')}):
            first, second = kit.parse('video', 'second')
        pending = []
        fake = mock.Mock()
        with (mock.patch.object(results_page, 'QGuiApplication', fake),
              mock.patch.object(results_page, 'threading') as threads,
              mock.patch.object(direct_media, 'verify', lambda info, opt: info['id'] + opt.format),
              mock.patch.object(WIN, 'notify')):
            threads.Thread.side_effect = lambda target, daemon: mock.Mock(start=lambda: pending.append(target))
            put = fake.clipboard.return_value.setText
            WIN._copy_direct(token_of(first))
            first.combo.setCurrentIndex(1)
            pending.pop()()
            kit.spin()
            put.assert_not_called()
            WIN._copy_direct(token_of(first))
            WIN._copy_direct(token_of(second))
            pending.pop()()
            pending.pop()()
            kit.spin()
            put.assert_called_once_with('two' + second.combo.currentData().format)
            with mock.patch.object(direct_media, 'verify', return_value=''):
                WIN._copy_direct(token_of(first))
                pending.pop()()
                kit.spin()
            self.assertEqual(put.call_count, 1)
            fake.clipboard.return_value.text.assert_not_called()

    def test_extract_audio_cancel_button(self):
        task = kit.download(core.MERGING, stage='提取音轨')
        WIN._go('tasks')
        kit.spin(least=4)
        view = WIN.task_views[task.id]
        view.refresh(force=True)
        self.assertTrue(view.b2.isEnabled())
        with mock.patch.object(WIN.manager, 'cancel') as cancel:
            view.b2.click()
            cancel.assert_called_once_with(task)

    def test_merge_shows_progress_and_time_left(self):
        """合并、转换时：知道干到哪了就写百分比和大约还要多久，进度条照着走；不知道时还是「…」和来回走的进度条"""
        task = kit.download(core.MERGING, stage='合并音视频')
        WIN._go('tasks')
        kit.spin(least=4)
        view = WIN.task_views[task.id]
        view.refresh(force=True)
        self.assertEqual(view.status.text(), '合并音视频…')
        task.post, task.post_eta = 0.43, 72
        view.refresh(force=True)
        self.assertEqual(view.status.text(), '合并音视频 43% · 还要约 1 分 12 秒')
        task.status, task.post = core.RUNNING, 0.9          # 不在合并了：留下的数字不拿来用
        view.refresh(force=True)
        self.assertNotIn('还要约', view.status.text())

    def test_extract_audio_clip(self):
        from app import results_page
        row, = kit.parse('video')
        WIN._set_preset('audio')
        opt = row.combo.currentData()
        self.assertEqual(opt.convert, 'm4a')
        with mock.patch.object(results_page, 'SectionDialog') as dialog:
            dialog.return_value.exec.return_value = False
            WIN._download_section(token_of(row))
            dialog.return_value.set_quality.assert_called_once_with(row.video.options.index(opt))

    def test_keep_audio_choice(self):
        row, = kit.parse('video')
        row.video.title = '很长的标题' * 50
        for target in ('m4a', 'mp3'):
            combo = row.combo
            index = next(i for i in range(combo.count()) if combo.itemData(i).convert == target)
            combo.setCurrentIndex(index)
            combo.activated.emit(index)
            WIN._render_result(row)
            kit.spin()
            self.assertEqual(row.combo.currentData().convert, target)
            self.assertTrue(WIN._download_row(token_of(row)))
        self.assertCountEqual([t.option.convert for t in WIN.manager.tasks], ['m4a', 'mp3'])

    def test_download_from_card(self):
        """从卡片上点「下载」：下载页有了任务，卡片下面有了进度条；再点不重复加；下好了再点先问一声"""
        row, gal = kit.parse('video', 'gallery')
        for r in (row, gal):
            self.assertTrue(WIN._download_row(token_of(r)))
        kit.spin()
        self.assertEqual((len(WIN.manager.tasks), len(WIN.task_lines)), (2, 2))
        kit.look(WIN, 'downloading')
        WIN._download_all()
        self.assertFalse(WIN._download_row(token_of(row)))
        self.assertEqual(len(WIN.manager.tasks), 2)
        done = []
        for t in list(WIN.manager.tasks):
            for status in (core.RUNNING, core.MERGING, core.DONE):
                t.status, t.filepath = status, kit.saved_file(f'{t.id}.mp4')
                WIN._on_task_updated(t)
                kit.spin()
                kit.click_all(lambda: WIN.task_lines[t.id], skip=('删除|移除|取消|停止',))
            done.append(t)
        kit.settle()
        self.assertTrue(row.badge.isVisible(), '卡片上要有「已下载」')
        for t in done:
            WIN._remove_task(t)
        for answer, n in (('取消', 0), ('打开已有文件', 0), ('重新下载', 1)):
            kit.step(lambda: WIN._download_row(token_of(row)),
                     (ui.Dialog, lambda d: next(b for b in kit.buttons(d) if b.text() == answer).click()))
            self.assertEqual(len(WIN.manager.tasks), n, answer)

    def test_covers(self):
        """保存封面：封面还没下好时先记着，下好了再存"""
        row, = kit.parse('video')
        WIN._save_cover(token_of(row))
        kit.spin(lambda: not WIN._pending_cover_saves and WIN.thumbs.has_raw(row.cover_url), why='封面下好再存')
        WIN._save_cover(token_of(row))
        self.assertGreaterEqual(len([n for n in os.listdir(kit.SAVE) if '[封面]' in n]), 2)

    def test_pan_cards(self):
        with self.subTest('要提取码'):
            card = kit.pan_card(locked=True)
            self.assertEqual(card.state, 'password')
            kit.look(WIN, 'pan-password')
            for pwd in ('错的', 'abcd'):
                card.open(pwd)
                kit.spin(lambda: card.state != 'opening', why='再开一次')
            self.assertEqual(card.state, 'list')
        for why in ('分享已经取消', '连不上，请检查代理设置'):
            def make():
                ENGINE.fails['openShare'] = why
                card = kit.pan_card()
                self.assertEqual(card.state, 'error')
                return card
            with self.subTest(why):
                self.check(f'pan-{why}', make)
        with self.subTest('文件列表'):
            kit.reset()
            card = kit.pan_card()
            ENGINE.fails['listDir'] = '没有网络'
            card.tree.topLevelItem(1).setExpanded(True)
            kit.spin(least=10)
            ENGINE.fails.clear()
            card.tree.topLevelItem(0).setExpanded(True)
            ENGINE.event('listProgress', {'sessionId': 's1', 'dirId': 'd1', 'loaded': 1, 'total': 3, 'entries': ENGINE.do_listDir('s1', 'd1')[:1]})
            kit.spin(least=10)
            card.search.setText('第1集')
            kit.spin(lambda: card.find_label.text().startswith('找到') and card._tree_req is None, why='搜完')
            self.assertEqual(card.find_label.text(), '找到 3 个')
            kit.look(WIN, 'pan-search')
            card.tree.set_all(False)
            card._select_matches()
            card.search.setText('')
            kit.spin(lambda: not card.find_label.text(), why='不搜了')
            self.assertEqual(len(card.tree.picked()), 3)
            card.tree.set_all(True)
            for note in ('', '要登录才能下'):
                card.result['downloadNote'] = note
                card.recheck()
                kit.spin(least=10)
            card.tree.set_all(True)
            kit.clean('搜索、勾选')
            kit.tap(card.dl_btn)
            ENGINE.event('addProgress', {'sessionId': 's1', 'folders': 2, 'files': 10})
            kit.spin(lambda: WIN.pan_batches, why='开始下载')
            kit.spin(least=10)
            kit.look(WIN, 'pan-added')
            self.check('pan-list', kit.pan_card)
        with self.subTest('添加失败'):
            kit.reset()
            card = kit.pan_card()
            for why in ('没有网络', '打开的分享过期了'):
                ENGINE.fails['addShareTasks'] = why
                kit.tap(card.dl_btn)
                kit.spin(lambda: not card.adding and card.state == 'list', why='添加完')
                kit.look(WIN, 'pan-add-failed')

    def test_pan_batches(self):
        """下载页里的网盘任务：每种状态，展开文件，进度事件，全部下完 / 有的失败时的提醒"""
        for status in ('queued', 'running', 'paused', 'failed', 'completed'):
            def make():
                b = kit.pan_batch(status, error='没有登录' if status == 'failed' else '', needLogin=status == 'failed', filePath=kit.saved_file())
                WIN._go('tasks')
                view = WIN.pan_views[b.id]
                view._toggle_files()
                ENGINE.event('progress', {'items': [{'id': i, 'downloaded': 20 << 20, 'size': 50 << 20, 'speed': 1 << 20, 'eta': 5}
                                                    for i in b.task_ids], 'totalSpeed': 3 << 20})
                view.refresh()
                WIN._pan_check_batches()
                return view
            with self.subTest(status):
                self.check(f'pan-batch-{status}', make)
        kit.reset()
        kit.pan_batch('failed', error='没有网络')
        for how in (WIN._pause_all, WIN._resume_all, WIN._clear_finished):
            kit.step(how, loose=True)

    def test_telegram_cards(self):
        card = kit.tg_card()
        self.assertEqual(card.state, 'list')
        kit.look(WIN, 'tg-list')
        for kind in ('audio', 'file', 'video'):
            card._switch(kind)
            kit.spin(least=10)
            kit.look(WIN, f'tg-{kind}')
        for text in ('说明 3', '没有这种', ''):
            card._filter(text)
            kit.look(WIN, 'tg-filter')
        rows = [card.list.topLevelItem(i) for i in range(3)]
        rows[0].setCheckState(0, Qt.Checked)
        card.list._double(rows[1], 0)
        self.assertEqual(len(card.picked()), 2)
        card.only(card.by_id and next(iter(card.by_id)))
        card._set_all(True)
        card._scan_all_clicked()
        card.stop_scan()
        ENGINE.event('tgScanProgress', {'sessionId': 'tg1', 'kind': 'video', 'loaded': 5, 'total': 40})
        kit.spin(lambda: not card.scan_req, why='扫描完')
        kit.clean('频道里的文件')
        kit.tap(card.dl_btn)
        kit.spin(lambda: WIN.pan_batches, why='开始下载')
        for t in ENGINE.known.values():
            t['status'] = 'completed'
        ENGINE.event('tasks', {'updated': list(ENGINE.known.values()), 'removed': []})
        kit.spin()
        kit.look(WIN, 'tg-done')
        self.check('tg', kit.tg_card)
        for why in ('请先登录 Telegram', '没有这个频道'):
            def make():
                ENGINE.fails['tgOpen'] = why
                return kit.tg_card()
            with self.subTest(why):
                self.check(f'tg-{why}', make)

    def test_engine_codes_override_words(self):
        kit.reset()
        card = kit.tg_card()
        for message, code, state in [('请先登录', 'other', 'error'), ('别的提示', 'login_expired', 'login'),
                                     ('已取消', 'api_required', 'login'), ('请先登录', '', 'login')]:
            with self.subTest(message=message, code=code):
                card._on_open(None, pan.EngineMessage(message, code))
                self.assertEqual(card.state, state)
                self.assertEqual(card.error, message)

    def test_cloud_marks(self):
        """连了谷歌云盘时：开关、任务和记录上的上传进度；下载好的自动上传"""
        for state in ('queued', 'running', 'failed', 'done'):
            with self.subTest(state), kit.cloud_on(state) as cloud:
                kit.reset()
                old = kit.seed()
                WIN._go('tasks')
                t = kit.download(core.DONE, filepath=old.here['filepath'])
                WIN.cloud_upload_task(t, manual=True)
                WIN.cloud_upload_record(old.here)
                b = kit.pan_batch(filePath=old.here['filepath'])
                WIN.cloud_flag_batch(b.id)
                n = len(cloud.added)
                for x in ENGINE.known.values():
                    x['status'] = 'completed'
                ENGINE.event('tasks', {'updated': list(ENGINE.known.values()), 'removed': []})
                kit.spin(lambda: len(cloud.added) > n, why='下完自动上传')
                with kit.expect('谷歌云盘上传失败') if state == 'failed' else contextlib.nullcontext():
                    for group in (t.cloud_group, f'batch:{b.id}', f'rec:{old.here["id"]}'):
                        WIN._cloud_on_change({'group': group, 'title': '标题'})
                WIN.cloud_open_root()
                kit.look(WIN, f'cloud-{state}')
                WIN._go('history')
                WIN._show_downloads()
                kit.settle()
                kit.look(WIN, f'cloud-history-{state}')
                WIN._cloud_announced.clear()


@needs('PySide6')
class WindowTest(kit.Smoke):
    def test_merge_count(self):
        tasks = [types.SimpleNamespace(status=s, speed=0) for s in [core.RUNNING] * 3 + [core.MERGING]]
        with mock.patch.object(WIN.manager, 'tasks', tasks), mock.patch.object(WIN, 'tray') as tray, \
                mock.patch.object(WIN.nav_tasks, 'set_badge') as badge, mock.patch.object(WIN, 'isVisible', return_value=True):
            WIN._refresh_status()
            tip = tray.setToolTip.call_args.args[0]
            self.assertIn('下载中 3 个', tip)
            self.assertIn('处理中 1 个', tip)
            self.assertIn('处理中 1 个', WIN.parse_status.text())
            badge.assert_called_with('4')

    def test_look(self):
        """深浅色、纯黑、收起侧边栏、最小的窗口：每一页都画一遍"""
        kit.seed()
        kit.parse('video', 'gallery')
        kit.pan_card()
        kit.tg_card()
        for _what, make in kit.task_states():
            make()
        looks = {'深色': lambda: WIN.apply_theme('dark'), '纯黑': lambda: WIN.apply_oled(True), '不纯黑': lambda: WIN.apply_oled(False),
                 '浅色': lambda: WIN.apply_theme('light'), '收起侧边栏': lambda: WIN._set_collapsed(True),
                 '最小的窗口': lambda: WIN.resize(WIN.minimumSize()), '展开侧边栏': lambda: WIN._set_collapsed(False),
                 '宽侧边栏': lambda: WIN.set_side_width(400), '最大化': WIN.showMaximized, '还原': WIN.showNormal,
                 '跟随系统': lambda: WIN.apply_theme('system')}
        for what, how in looks.items():
            with self.subTest(what):
                how()
                kit.spin(least=45)              # 换深浅色有一段 160 毫秒的过渡
                for page in WIN.pages:
                    WIN._go(page)
                    kit.spin()
                    kit.look(WIN, f'{what}-{page}')
                kit.clean(what)
        WIN.resize(1280, 860)

    def test_home(self):
        """首页和输入框：粘贴、回车、剪贴板提示条、从文件导入、识别二维码、拖进来"""
        clip = QGuiApplication.clipboard()
        WIN._new_parse()
        kit.spin(least=10)
        kit.look(WIN, 'home')
        WIN._refresh_greeting()
        clip.setText('https://example.com/video')
        WIN._on_app_state(Qt.ApplicationActive)
        kit.spin(least=4)
        kit.look(WIN, 'clip-bar')
        WIN._parse_clip()
        WIN._hide_clip_bar()
        WIN._new_parse()
        WIN._back_to_results()
        for how in (WIN._paste_and_parse, WIN._hotkey_parse):
            for text in ('看看 https://example.com/page', '没有链接', ''):
                clip.setText(text)
                kit.step(how, loose=True)
                kit.clean(f'{how.__name__} {text}')
        edit = WIN.composer.edit
        edit.setPlainText('https://example.com/live')
        QTest.keyClick(edit, Qt.Key_Return, Qt.ShiftModifier)           # 换行，不解析
        self.assertNotIn('https://example.com/live', [r.url for r in WIN.rows.values()])
        QTest.keyClick(edit, Qt.Key_Return)
        kit.parsed()
        self.assertIn('https://example.com/live', [r.url for r in WIN.rows.values()])

        from app import qr_import
        picture = QMimeData()
        picture.setImageData(QImage(kit.picture()))
        with mock.patch.object(qr_import, 'decode_qimage', lambda _img: ['https://example.com/gallery']):       # 截图、图片里的二维码
            edit.insertFromMimeData(picture)
            clip.setMimeData(picture)
            WIN._paste_and_parse()
        kit.parsed()
        self.assertIn('https://example.com/gallery', [r.url for r in WIN.rows.values()])
        links = kit.saved_file('链接.txt', 'https://example.com/live\nhttps://pan.quark.cn/s/abc\nhttps://t.me/some_channel\n'.encode())
        torrent = kit.saved_file('种子.torrent', b'd4:infod4:name1:aee')
        for what, files, how in (('导入链接', [links], WIN._import_links), ('二维码', [kit.picture(), links], WIN._qr_pick_files),
                                 ('种子', [torrent], WIN._open_torrent_files)):
            with self.subTest(what):
                kit.FILES[:] = files
                kit.step(how, loose=True)
                kit.spin(least=10)
                kit.clean(what)
        for path in (torrent, kit.picture(), links):
            with self.subTest('拖进来', path=os.path.basename(path)):
                mime = QMimeData()
                mime.setUrls([QUrl.fromLocalFile(path)])
                WIN.dragEnterEvent(QDragEnterEvent(QPoint(5, 5), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier))
                WIN.dragMoveEvent(QDragMoveEvent(QPoint(5, 5), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier))
                WIN.dropEvent(QDropEvent(QPointF(5, 5), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier))
        kit.parsed()

    def test_sidebar(self):
        """侧边栏：分区展开收起、点记录、拖宽、双击恢复"""
        old = kit.seed(more=25)
        for key in ('video', 'pan'):
            for s in WIN.history.sections(key):
                for _ in range(2):
                    WIN._toggle_section(s['id'])
                    kit.settle()
                    kit.look(WIN, 'sidebar')
        WIN._open_recent(old.here)
        WIN._open_recent(old.gone)
        self.assertTrue(any(o[0] == 'startfile' for o in kit.OPENED))
        for rec in old.parses.values():
            WIN._reparse_record(rec)
            kit.spin(least=10)
        grip = WIN.side_grip
        QTest.mousePress(grip, Qt.LeftButton, pos=QPoint(3, 300))
        QTest.mouseMove(grip, QPoint(60, 300))
        QTest.mouseRelease(grip, Qt.LeftButton, pos=QPoint(60, 300))
        self.assertGreater(WIN.sidebar.width(), WIN.SIDE_W)
        QTest.mouseDClick(grip, Qt.LeftButton)
        self.assertEqual(WIN.side_width(), WIN.SIDE_W)

    def test_title_bar(self):
        """右上角画出来的最小化、最大化按钮（关闭在 QuitTest 里点）"""
        bar = WIN.frameless.buttons
        for b in (bar.bmin, bar.bmax, bar.bclose):
            kit.hover(b)
            kit.look(b)
            kit.leave(b)
            if b is not bar.bclose:
                b.click()
                kit.spin(least=4)
                kit.look(WIN, 'caption')
                WIN.showNormal()

    def test_notices(self):
        """窗口底部、侧边栏的提示：新内核、新版本、B站登录状态"""
        for how in (lambda: WIN._on_core_update('2099.01.01', '2026.01.01'), lambda: WIN._on_core_ready('2099.01.01'),
                    WIN._on_core_latest, lambda: WIN.notify('一句话'), lambda: WIN.notify('出错了', 'error'),
                    lambda: WIN._on_bili_status({'name': '小明', 'vip': False, 'expired': False, 'offline': True}),
                    lambda: WIN._on_bili_status({'name': '', 'expired': True}), lambda: WIN._on_bili_status(None),
                    lambda: WIN._cookies_imported(['x.txt']),
                    WIN._check_all_done, WIN._refresh_status, WIN._minute_tick, WIN._on_system_resume, WIN._check_core_update):
            kit.step(how, loose=True)
            kit.look(WIN, 'notice')
            kit.clean('提示')
        with mock.patch.object(gui.MainWindow, '_restart', lambda self: kit.OPENED.append(('restart',))):
            WIN._on_core_ready('2099.01.01')
            kit.buttons(WIN.notice)[0].click()                  # 立即重启
        self.assertIn(('restart',), kit.OPENED)
        with kit.expect('更新解析内核失败'):
            WIN._on_core_retry('没有网络')
        WIN._core_new, WIN._core_pending, WIN._core_latest = '', False, False

    def test_bili_check(self):
        """启动后查 B站登录：有效、失效、没连上"""
        for info in ({'name': '小明', 'vip': True, 'vip_label': '大会员', 'refresh': 'ok'}, None, OSError('没有网络')):
            with (self.subTest(info), mock.patch.object(bilibili, 'is_logged_in', lambda: True),
                  mock.patch.object(bilibili, 'ensure_fresh', mock.Mock(side_effect=[info]))):
                WIN.bili_account = None
                WIN._check_bili()
                kit.spin(lambda: not WIN._bili_checking, why='查完')
                self.assertEqual(WIN.bili_account.get('name'), '小明' if isinstance(info, dict) else '' if info else None)
                kit.look(WIN, 'bili')
        WIN._bili_retry.stop()
        WIN._on_bili_status(None)

    def test_hide_and_show(self):
        """缩小再打开：期间变了的任务要补画"""
        t = kit.download(core.RUNNING)
        WIN._go('tasks')
        WIN.showMinimized()
        kit.spin()
        t.progress = 0.9
        WIN._on_task_updated(t)
        WIN._show_from_tray()
        kit.spin(least=4)
        self.assertFalse(WIN._stale_views)


@needs('PySide6')
class QuitTest(kit.Smoke):
    def reopen(self):
        """像重新打开软件那样开一个新窗口（这一次电脑有托盘）"""
        global WIN
        with mock.patch.object(QSystemTrayIcon, 'isSystemTrayAvailable', lambda: True):
            WIN = kit.open_window()
        kit.spin(least=60)

    def test_quit_and_reopen(self):
        """退出：没下完的先问一声；设置、任务都存好，再打开还在。有托盘时点关闭只是缩到托盘"""
        kit.seed()
        kit.download(core.RUNNING, progress=0.4)
        kit.download(core.PAUSED, vid='v2', progress=0.5)
        kit.download(core.RUNNING, vid='v3', live=True, recorded=65.0)          # 直播不能接着录，不存
        kit.pan_batch('running')
        kit.step(WIN.close, ui.Dialog)                  # 按 Esc：不退
        self.assertTrue(WIN.isVisible())
        WIN.settings.nickname = '改过的名字'
        kit.run_loop(lambda: kit.step(WIN._quit, (ui.Dialog, kit.agree)))
        self.assertFalse(WIN.isVisible())

        self.reopen()
        self.assertEqual(WIN.settings.nickname, '改过的名字')
        self.assertEqual(sorted(t.video.title for t in WIN.manager.tasks), ['任务 v1', '任务 v2'])
        self.assertEqual({t.status for t in WIN.manager.tasks}, {core.PAUSED})
        self.assertEqual(len(WIN.pan_batches), 1)
        WIN._go('tasks')
        kit.look(WIN, 'reopened')

        WIN.settings.close_to_tray, WIN.settings.tray_hint_shown = True, False
        WIN.close()
        self.assertFalse(WIN.isVisible())
        self.assertTrue(WIN.settings.tray_hint_shown)
        QGuiApplication.clipboard().setText('https://example.com/page')
        for a in WIN.tray.contextMenu().actions():
            if not a.isSeparator():
                kit.must_work(a)
            if a.text() in ('显示主窗口', '解析剪贴板里的链接'):
                a.trigger()
                kit.spin()
                self.assertTrue(WIN.isVisible(), a.text())
                WIN.hide()
        WIN._show_from_tray()
        kit.parsed()
        self.assertEqual([r.url for r in WIN.rows.values()], ['https://example.com/page'])

    def test_restart_for_new_core(self):
        """「更新内核后重试」：重启以后，刚才像是内核过期的那几个链接自动重新解析"""
        row, = kit.parse('video')
        kit.fail(row, outdated=True)
        WIN._core_pending = True
        with mock.patch.object(gui.MainWindow, '_spawn_self', lambda self: kit.OPENED.append(('restart',))):
            kit.run_loop(WIN._update_core_and_retry)
        self.assertIn(('restart',), kit.OPENED)
        self.reopen()
        kit.spin(lambda: WIN.rows, why='自动重新解析')
        kit.parsed()
        self.assertEqual([(r.url, r.state) for r in WIN.rows.values()], [('https://example.com/video', 'ok')])


START = '''
import runpy, socket, sys
def no(*a, **k): raise OSError('测试里不许连网')
socket.socket.connect = socket.socket.connect_ex = socket.getaddrinfo = no
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from app import pan
pan.Engine.start = lambda self, _dir: None
real = QApplication.exec
def wait_and_quit(*_a):
    win, = [w for w in QApplication.topLevelWidgets() if type(w).__name__ == 'MainWindow' and w.isVisible()]
    QTimer.singleShot(1500, win._quit)
    print('主窗口出来了', flush=True)
    return real()
QApplication.exec = wait_and_quit
sys.argv = ['main.py']
runpy.run_path('main.py', run_name='__main__')
'''


@needs('PySide6')
class StartTest(unittest.TestCase):
    def _probe(self, body):
        # 在独立进程走真正的 run 和退出流程，超时也只影响测试进程。
        with tempfile.TemporaryDirectory(prefix='vd-test-') as box, mock.patch.object(subprocess.Popen, '__init__', kit.POPEN):
            data = os.path.join(box, 'VideoDownloader')
            os.mkdir(data)
            with open(os.path.join(data, 'config.json'), 'w', encoding='utf-8') as f:
                json.dump(kit.QUIET, f)
            env = {**os.environ, 'APPDATA': box, 'QT_QPA_PLATFORM': 'offscreen', 'PYTHONIOENCODING': 'utf-8'}
            code = START.replace('QTimer.singleShot(1500, win._quit)', body)
            if 'request.commitDataRequest' in body:
                # 系统传给 Qt 的 QSessionManager 引用不能伪造或传 None。仅把注销信号换成可控的。
                code = code.replace("sys.argv = ['main.py']", '''
from app import gui
from PySide6.QtCore import QObject, Signal
class Session(QObject):
    commitDataRequest = Signal(object)
    def __getattr__(self, name):
        return getattr(self.application, name)
request = Session()
setup = gui.setup_app
def wrap(argv):
    request.application = setup(argv)
    return request
gui.setup_app = wrap
sys.argv = ['main.py']
''')
            r = subprocess.run([sys.executable, '-c', code], cwd=ROOT, env=env, capture_output=True, timeout=35)
            end = time.monotonic()
            said = (r.stdout + r.stderr).decode('utf-8', 'replace')
            self.assertEqual(r.returncode, 0, said)
            with open(os.path.join(data, 'logs', 'app.log'), encoding='utf-8') as f:
                return said, f.read(), os.listdir(os.path.join(data, 'logs')), end

    def test_close_pools(self):
        said, *_ = self._probe('''
    from app.library_ui import LibraryCovers
    win.library_covers = LibraryCovers(win.thumbs, win)
    pools = [win.parser.pool, win.parser.slow, win.thumbs.pool, win.gallery_images.pool, win.library_covers.pool, win._io]
    def close():
        win.pan.stop = lambda: print('visible', win.isVisible(), flush=True)
        win._quit()
        print('closed', sum(p._shutdown for p in pools), flush=True)
    QTimer.singleShot(400, close)
''')
        self.assertIn('visible False', said)
        self.assertIn('closed 6', said)

    def test_commit_session(self):
        said, *_ = self._probe('''
    def commit():
        win.pan.stop = lambda: print('saved for session', flush=True)
        request.commitDataRequest.emit(None)
        print('session finished', flush=True)
        QTimer.singleShot(200, QApplication.quit)
    QTimer.singleShot(350, commit)
''')
        self.assertIn('saved for session', said)
        self.assertLess(said.index('saved for session'), said.index('session finished'))

    @unittest.skipUnless(sys.platform == 'win32', 'Windows 进程退出')
    def test_bounded_exit(self):
        said, _, _, end = self._probe('''
    import time
    win.parser.pool.submit(time.sleep, 14)
    def end():
        print('quit-time', time.monotonic(), flush=True)
        win._quit()
    QTimer.singleShot(350, end)
''')
        self.assertLess(end - float(said.split('quit-time ')[1].splitlines()[0]), 10, said)

    def test_error_reports(self):
        said, log, files, _ = self._probe('''
    import threading, faulthandler
    def problem():
        raise RuntimeError('thread-report token=TestOnly123')
    def fail():
        t = threading.Thread(target=problem)
        t.start()
        t.join(2)
        try:
            raise ValueError('paint-report token=TestOnly123')
        except ValueError as e:
            sys.last_exc, sys.last_value, sys.last_traceback = e, e, e.__traceback__
            sys.excepthook(*sys.exc_info())
        print('handled', faulthandler.is_enabled(), all(getattr(sys, k, None) is None
              for k in ('last_exc', 'last_value', 'last_traceback')), flush=True)
        win._quit()
    QTimer.singleShot(350, fail)
''')
        self.assertIn('thread-report', log)
        self.assertIn('paint-report', log)
        self.assertNotIn('TestOnly123', log)
        self.assertIn('handled True True', said)
        self.assertIn('crash.log', files)

    def test_start_and_quit(self):
        """真的从 main.py 启动（上面的窗口是 guikit 自己搭的，不走 main.py 和 gui.run()，那几行改坏了看不出来）：
        不用屏幕、不连网、不开网盘引擎，数据放在另一个临时文件夹，窗口出来 1.5 秒后退出"""
        with tempfile.TemporaryDirectory(prefix='vd-test-') as box, mock.patch.object(subprocess.Popen, '__init__', kit.POPEN):
            data = os.path.join(box, 'VideoDownloader')
            os.mkdir(data)
            with open(os.path.join(data, 'config.json'), 'w', encoding='utf-8') as f:
                json.dump(kit.QUIET, f)
            env = {**os.environ, 'APPDATA': box, 'QT_QPA_PLATFORM': 'offscreen', 'PYTHONIOENCODING': 'utf-8'}
            r = subprocess.run([sys.executable, '-c', START], cwd=ROOT, env=env, capture_output=True, timeout=120)
            said = (r.stdout + r.stderr).decode('utf-8', 'replace')
            self.assertEqual((r.returncode, '主窗口出来了' in said), (0, True), said)
            with open(os.path.join(data, 'logs', 'app.log'), encoding='utf-8') as f:
                log = f.read()
            self.assertNotRegex(log, r' (WARNING|ERROR|CRITICAL) ', log)


# ------------------------------------------------------------ 名字、参数都对得上
BRIDGES = [os.path.join(BRIDGE, n) for n in sorted(os.listdir(BRIDGE)) if n.endswith('.py')]


def app_code():
    """app/ 里的代码：模块名 → 语法树"""
    return {name: parsed_file(path) for name, path in kit.app_files().items()}


def parsed_file(*path):
    with open(os.path.join(*path), encoding='utf-8') as f:
        return ast.parse(f.read())


def self_names(node, only=None):
    """一个类的代码里：(给 self.xxx 赋过值的名字, [(用到的 self.xxx, 第几行)], [(叫的 self.xxx, 那一句)])"""
    made, used, called = set(), [], []
    for fn in (node.body if only is None else [only]):
        if isinstance(fn, ast.AnnAssign):               # dataclass 的字段
            made.add(fn.target.id)
        if not isinstance(fn, ast.FunctionDef) or not fn.args.args or 'staticmethod' in [getattr(d, 'id', '') for d in fn.decorator_list]:
            continue
        me, todo = fn.args.args[0].arg, list(fn.body)
        while todo:
            n = todo.pop()
            if isinstance(n, ast.ClassDef):             # 里面又定义了一个类：它的 self 是另一个
                continue
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == me:
                if isinstance(n.ctx, ast.Store):
                    made.add(n.attr)
                else:
                    used.append((n.attr, n.lineno))
            elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and getattr(n.func.value, 'id', '') == me:
                called.append((n.func.attr, n))
            todo += ast.iter_child_nodes(n)
    return made, used, called


class Names:
    """一份代码里的名字、式子是 app/ 的什么：模块、函数、类，或者 (类,) = 这个类造出来的一个；看不出来是 None。here：这份代码自己的模块。
    同一个名字在别处又当成别的用（参数、循环变量），就不认它；模块例外，没有人这么写"""

    def __init__(self, tree, here, mods):
        self.known, self.gives = {}, {}
        sure, later = collections.defaultdict(list), []         # 名字 → 每一处给它的是什么；还有「名字 = 式子」
        methods = {id(f) for c in ast.walk(tree) if isinstance(c, ast.ClassDef) for f in c.body}
        stored = {id(n): n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
        for n in ast.walk(tree):
            mod = from_app(n, here)
            if mod is not None:
                for a in n.names:
                    sure[a.asname or a.name].append(mods[a.name] if not mod and a.name in mods else getattr(mods.get(mod or '__init__'), a.name, None))
            elif isinstance(n, (ast.FunctionDef, ast.ClassDef)) and id(n) not in methods:
                sure[n.name].append(getattr(here, n.name, None) if n in tree.body else None)
                if isinstance(n.body[-1], ast.Return):
                    self.gives[n.name] = n.body[-1].value
            elif isinstance(n, ast.arg):
                sure[n.arg].append(None)
            elif isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                name = stored.pop(id(n.targets[0]))
                if not (isinstance(n.value, ast.Constant) and n.value.value is None):
                    later.append((name, n.value))
        for name in stored.values():
            sure[name].append(None)
        for _ in range(4):              # 一处写 _core = core，另一处写 core = _core，再一处 h = core.X()：多认几遍
            got = {k: list(v) for k, v in sure.items()}
            for name, value in later:
                got.setdefault(name, []).append(self(value))
            self.known = {k: w[0] for k, v in got.items() if (w := [x for x in v if x is not None]) and all(x == w[0] for x in w)
                          and (len(w) == len(v) or isinstance(w[0], types.ModuleType))}

    def __call__(self, x):
        if isinstance(x, ast.Name):
            return self.known.get(x.id)
        if isinstance(x, ast.Attribute):
            base = self(x.value)
            return getattr(base, x.attr, None) if isinstance(base, types.ModuleType) else None
        if isinstance(x, ast.Call):
            what = self(x.func)
            if isinstance(what, type):
                return (what,)
            what = self(self.gives.get(getattr(x.func, 'id', '')))          # def _gd(): from app import gdrive; return gdrive
            return what if isinstance(what, types.ModuleType) else None


def from_app(n, here):
    """from app.x import …、from .x import …：返回 x，整个 app 是空的；别的返回 None"""
    if isinstance(n, ast.ImportFrom):
        if n.level:
            parent = here.__package__.split('.')[1:] if here else []
            return '.'.join(parent[:len(parent) + 1 - n.level] + ([n.module] if n.module else []))
        if n.module and n.module.split('.')[0] == 'app':
            return n.module[4:]


def wrong_call(f, call, bound=0):
    """照 f 的参数表，这样叫行不行：不行就返回为什么。带 *args、**kw 的看不出来，C 写的函数没有参数表，都不管"""
    if any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords):
        return ''
    try:
        want = inspect.signature(f)
    except (TypeError, ValueError):
        return ''
    try:
        want.bind(*[None] * (bound + len(call.args)), **{k.arg: None for k in call.keywords})
    except TypeError as e:
        return str(e)


@needs('PySide6')
class NameTest(unittest.TestCase):
    """点不到的地方兜底：代码里用到的每个 self.xxx、模块.xxx 真的要有，叫的时候参数也要对（搬了家、改了名，漏改一处就在这里露馅）。
    手机版的两个桥、main.py 也查：它们用的是同一份 app/，电脑上点不到"""

    @classmethod
    def setUpClass(cls):
        cls.trees = app_code()
        cls.mods = kit.app_modules()
        cls.classes = {getattr(cls.mods[m], n.name): (m, *self_names(n)) for m, t in cls.trees.items() for n in t.body
                       if isinstance(n, ast.ClassDef)}
        cls.files = {f'app/{m}.py': (t, cls.mods[m]) for m, t in cls.trees.items()}
        cls.files.update({os.path.basename(p): (parsed_file(p), None) for p in (*BRIDGES, os.path.join(ROOT, 'main.py'))})
        cls.owners = {'win': [gui.MainWindow], 'bridge': [gui.Bridge, comment_ui._Bridge], 'settings': [config.Settings],
                      'manager': [core.DownloadManager], 'history': [history.History], 'pan': [pan.Engine], 'engine': [pan.Engine],
                      'settings_panel': [settings_dialog.SettingsPanel], 'composer': [ui.Composer]}

    def none(self, bad):
        self.assertFalse(bad, '\n' + '\n'.join(bad))

    def whole(self, cls):
        """主窗口是几个类拼起来的：拼在一起的都算"""
        return [k for k in self.classes if issubclass(k, cls)]

    def has(self, cls, name):
        """cls 的东西上有没有 name：类里有的、哪个方法里给 self.name 赋过值的"""
        return any(hasattr(k, name) for k in self.whole(cls)) or \
            any(name in self.classes[k][1] for w in self.whole(cls) for k in w.__mro__ if k in self.classes)

    def wrong_method(self, cls, name, call):
        """在 cls 的东西上叫 name：没有这个方法、参数不对，返回为什么；看不出来的返回空的"""
        why = ''
        for k in self.whole(cls):
            f = inspect.getattr_static(k, name, None)
            if any(name in self.classes[c][1] for c in k.__mro__ if c in self.classes):
                return ''                       # self.name = 一个函数：不知道是哪个
            bound = not isinstance(f, staticmethod)
            f = getattr(f, '__func__', f)
            if not inspect.isfunction(f) or not f.__module__.startswith('app'):
                return ''
            why = wrong_call(f, call, bound)
            if not why:
                return ''
        return why

    def shared(self, n):
        """win.xxx、self.settings.xxx 这种：是哪一样东西"""
        what, at = (n.value.attr, n.value.value) if isinstance(n.value, ast.Attribute) else (getattr(n.value, 'id', ''), None)
        mine = what == 'win' or getattr(at, 'id', '') in ('self', 'win') or getattr(at, 'attr', '') == 'win'
        return what if what in self.owners and mine else ''

    def test_window_fields(self):
        """主窗口和各混入类用到的实例字段，要在主窗口构造函数里先声明或赋值。"""
        assigned, declared = set(), set()
        for cls in gui.MainWindow.__mro__:
            if cls not in self.classes:
                continue
            tree = self.trees[self.classes[cls][0]]
            obj = next(x for x in tree.body if isinstance(x, ast.ClassDef) and x.name == cls.__name__)
            for fn in obj.body:
                if not isinstance(fn, ast.FunctionDef):
                    continue
                fields = self_names(obj, only=fn)[0]
                fields.update(x.args[1].value for x in ast.walk(fn) if isinstance(x, ast.Call)
                              and getattr(x.func, 'id', '') == 'setattr' and len(x.args) == 3
                              and getattr(x.args[0], 'id', '') == 'self' and isinstance(x.args[1], ast.Constant))
                (declared if cls is gui.MainWindow and fn.name == '__init__' else assigned).update(fields)
        assigned.update(n.attr for tree in self.trees.values() for n in ast.walk(tree)
                        if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store) and getattr(n.value, 'id', '') == 'win')
        self.assertGreater(len(assigned | declared), 120)
        self.assertEqual(set(), assigned - declared)

    def test_window_pages(self):
        for method, module in [('_check_app_update', 'update_mixin'), ('_bili_login', 'bili_mixin'),
                               ('_refresh_history', 'history_page'), ('_build_sidebar', 'sidebar'),
                               ('_render_result', 'results_page')]:
            with self.subTest(method=method):
                self.assertEqual(getattr(gui.MainWindow, method).__module__, 'app.' + module)

    def test_result_branches(self):
        for name in ('_render_result', '_render_video', '_render_collection', '_render_status'):
            with self.subTest(name=name):
                self.assertTrue(callable(getattr(gui.MainWindow, name, None)))

    def test_widget_modules(self):
        for cls, module in [(gui.TaskView, 'task_views'), (gui.TaskHint, 'task_views'),
                            (gui.HistoryRow, 'history_rows'), (gui.ParseRow, 'history_rows'),
                            (gui.AccountButton, 'sidebar_widgets'), (gui.ResultCard, 'result_card'),
                            (gui.fmt_ago, 'fmt'), (gui.label, 'ui_kit')]:
            self.assertEqual(cls.__module__, 'app.' + module)

    def test_self(self):
        self.none([f'app/{m}.py:{line} {cls.__name__} 里没有 self.{name}' for cls, (m, _made, used, _called) in self.classes.items()
                   for name, line in used if not self.has(cls, name)])

    def test_shared_objects(self):
        """各处都在用的几样东西：win.xxx、self.settings.xxx、self.pan.xxx 这些"""
        used, made = [], set()
        for m, tree in self.trees.items():
            for n in ast.walk(tree):
                if isinstance(n, ast.Attribute) and self.shared(n):
                    made.add((self.shared(n), n.attr)) if isinstance(n.ctx, ast.Store) else used.append((m, n.lineno, self.shared(n), n.attr))
        self.assertGreater(len(used), 400)
        self.none([f'app/{m}.py:{line} {what} 上没有 {name}' for m, line, what, name in used
                   if (what, name) not in made and not any(self.has(cls, name) for cls in self.owners[what])])

    def test_modules(self):
        """from .模块 import 名字、模块.名字（给它赋值的也算：名字不对就白赋了），还有「x = 模块.类()」以后的 x.名字"""
        bad = []
        for at, (tree, here) in self.files.items():
            who = Names(tree, here, self.mods)
            for n in ast.walk(tree):
                mod = from_app(n, here)
                if mod is not None and mod != '_bundled':           # 安卓版构建时才有
                    bad += [f'{at}:{n.lineno} {mod or "app"} 里没有 {a.name}' for a in n.names
                            if not hasattr(self.mods[mod or '__init__'], a.name) and (mod or a.name not in self.mods)]
                base = who(n.value) if isinstance(n, ast.Attribute) else None
                if isinstance(base, types.ModuleType) and not hasattr(base, n.attr) or \
                        isinstance(base, tuple) and base[0] in self.classes and not self.has(base[0], n.attr):
                    bad.append(f'{at}:{n.lineno} {ast.unparse(n.value)} 里没有 {n.attr}')
        self.none(bad)

    def wrong_calls(self, at, tree, here):
        """一份代码里参数对不上的：(查了几处, [问题])"""
        who, n, bad = Names(tree, here, self.mods), 0, []
        for x in ast.walk(tree):
            if not isinstance(x, ast.Call):
                continue
            f, why = x.func, ''
            what, base = who(f), who(f.value) if isinstance(f, ast.Attribute) else None
            if what is not None:
                why = wrong_call(what, x)
            elif isinstance(base, tuple) and base[0] in self.classes:
                why = self.wrong_method(base[0], f.attr, x)
            elif isinstance(base, type) and isinstance(inspect.getattr_static(base, f.attr, None), (classmethod, staticmethod)):
                why = self.wrong_method(base, f.attr, x)
            elif isinstance(f, ast.Attribute) and self.shared(f):
                whys = [self.wrong_method(cls, f.attr, x) for cls in self.owners[self.shared(f)] if self.has(cls, f.attr)]
                why = whys[0] if whys and all(whys) else ''
            else:
                continue
            n += 1
            if why:
                bad.append(f'{at}:{x.lineno} {ast.unparse(x)[:90]}：{why}')
        return n, bad

    def test_calls(self):
        """叫 app/ 里的函数、方法，参数个数、名字都对得上。冒烟测试里外面的东西是假的，点不到的地方又没人叫，只有这里看得出来"""
        n, bad = 0, []
        for at, (tree, here) in self.files.items():
            count, wrong = self.wrong_calls(at, tree, here)
            n, bad = n + count, bad + wrong
        for cls, (m, _made, _used, called) in self.classes.items():
            n += len(called)
            bad += [f'app/{m}.py:{x.lineno} self.{name}：{why}' for name, x in called if (why := self.wrong_method(cls, name, x))]
        self.assertGreater(n, 5000)
        self.none(bad)

    def test_catches_wrong_calls(self):
        """真的查得出来：模块里的函数、直接 import 的、造出来的东西、类上的、主窗口上的"""
        for line in ('from app import core\n_core = core\ndef f():\n    core = _core\n    core.friendly_error()',
                     'from app.history import History\nh = None\ndef f():\n    global h\n    h = History("a")\n    h.record(1, 2, 3)',
                     'def g():\n    from app import gdrive\n    return gdrive\ng().Drive().account(1)',
                     'from app.config import Settings\nSettings.load(1)', 'from app import pan\npan.engine_path(x=1)', 'def f(win):\n    win._go()'):
            self.assertEqual(1, len(self.wrong_calls('x', ast.parse(line), None)[1]), line)


if __name__ == '__main__':
    kit.main()
