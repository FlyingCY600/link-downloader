"""链接、各网站和合集。"""
import json
import os
import struct
import sys
import threading
import time
import types
import unittest
from unittest import mock
from testkit import needs, BRIDGE
from app import core
from .support import core_settings
from . import _TMP


class ExtractUrlsTest(unittest.TestCase):
    def test_parentheses(self):
        cases = {
            '看 https://example.com/wiki/movie_(cut) 不错': 'https://example.com/wiki/movie_(cut)',
            '(见 https://a.com/x)。': 'https://a.com/x',
            'https://a.com/x).': 'https://a.com/x',
            'https://a.com/movie_(cut)).': 'https://a.com/movie_(cut)',
            '链接：https://www.bilibili.com/video/BV1xx411c7mD?p=2!': 'https://www.bilibili.com/video/BV1xx411c7mD?p=2',
        }
        for text, want in cases.items():
            self.assertEqual(core.extract_urls(text), [want], text)

    def test_bare_bv_id(self):
        """单独复制的 BV 号补成 B站 视频链接；链接里的 BV 号、长串里碰巧的一截不算"""
        v = 'https://www.bilibili.com/video/BV1xx411c7mD'
        cases = {
            'BV1xx411c7mD': [v],
            '【毛骨悚然】BV1xx411c7mD，好看': [v],
            '看这个 BV1xx411c7mD 和 https://b23.tv/abc': [v, 'https://b23.tv/abc'],
            'https://www.bilibili.com/video/BV1xx411c7mD?p=2 BV1xx411c7mD': [v + '?p=2'],
            'BV1xx411c7mD BV1xx411c7mD': [v],
            'xBV1xx411c7mD': [],                 # 前面紧挨着字母
            'BV1xx411c7mDx': [],                 # 太长
            'bv1xx411c7mD': [],                  # 小写开头不是 BV 号
            'BV2xx411c7mD': [],                  # 不是 BV1 开头
        }
        for text, want in cases.items():
            self.assertEqual(core.extract_urls(text), want, text)


class UnwrapLinksTest(unittest.TestCase):
    """迅雷链接、只有特征码的磁力，先还原成普通链接"""
    H = '08ada5a7a6183aae1e09d831df6748d566095a10'

    @staticmethod
    def thunder(s, enc='utf-8'):
        import base64
        return 'thunder://' + base64.b64encode(b'AA' + s.encode(enc) + b'ZZ').decode()

    def test_wrapped(self):
        self.assertEqual(core.unwrap_links('下载 ' + self.thunder('magnet:?xt=urn:btih:' + self.H)).strip(),
                         '下载  magnet:?xt=urn:btih:' + self.H)
        self.assertEqual(core.extract_urls(core.unwrap_links(self.thunder('http://a.com/电影 第1集.mp4', 'gbk'))),
                         ['http://a.com/%E7%94%B5%E5%BD%B1%20%E7%AC%AC1%E9%9B%86.mp4'])
        for bad in ('thunder://abcd', 'thunder://不是'):
            self.assertEqual(core.unwrap_links(bad), bad)

    def test_bare_hash(self):
        full = 'magnet:?xt=urn:btih:' + self.H
        for s in (self.H, f'  {self.H} ', f'特征码：{self.H}', f'magnet：？xt=urn:btih:{self.H}', f'urn:btih:{self.H}'):
            self.assertEqual(core.unwrap_links(s).strip(), full, s)
        self.assertEqual(core.unwrap_links('BCW2LJ5GDA5K4HQJ3AY56Z2I2VTASWQQ'), 'magnet:?xt=urn:btih:BCW2LJ5GDA5K4HQJ3AY56Z2I2VTASWQQ')
        # 不是磁力的：句子里的提交号、网址里的、普通英文；自动看剪贴板时连单独的 40 位也不认
        for s in (f'见提交 {self.H} 的改动', f'https://github.com/a/b/commit/{self.H}', 'abcdefghijklmnopqrstuvwxyzabcdef',
                  full + '&dn=Sintel&tr=udp%3A%2F%2Fa.org%3A6969', 'https://pan.baidu.com/s/1QwErTyUiOpAsDfGhJkLzX?pwd=ab12'):
            self.assertEqual(core.unwrap_links(s), s)
        self.assertEqual(core.unwrap_links(self.H, bare=False), self.H)

    def test_unsupported(self):
        self.assertIn('ed2k', core.no_link_reason('ed2k://|file|a.avi|1|' + self.H[:32] + '|/'))
        self.assertIn('FTP', core.no_link_reason(self.thunder('ftp://a:b@c.com/x.rmvb')))
        self.assertEqual(core.no_link_reason('随便一句话'), '')


@needs('yt_dlp')
class DouyinLiveTest(unittest.TestCase):
    """抖音图文：网页版源码里找出实况图，和分享接口给的图片按编号对上"""
    PAGE = ('<script>self.__pace_f.push([1,"7:[{\\"awemeId\\":\\"123\\",\\"images\\":[{\\"uri\\":\\"p/a\\",\\"video\\":null},")])</script>'
            '<script>self.__pace_f.push([1,"{\\"uri\\":\\"p/b\\",\\"video\\":{\\"uri\\":\\"v0200fg\\",\\"duration\\":2900,'
            '\\"playAddr\\":[{\\"src\\":\\"https://v26-web.douyinvod.com/x\\"}]}}]}]"])</script>')

    def test_find_and_merge(self):
        page = self.PAGE.replace('")])', '"])')
        ex = core.yt().extractors
        self.assertEqual(ex.douyin_lives(page), {'p/b': {'video_id': 'v0200fg', 'duration': 2.9, 'url': 'https://v26-web.douyinvod.com/x'}})
        self.assertEqual(ex.douyin_lives(None), {})
        images = [{'uri': u, 'url_list': [f'https://p.com/{u}.jpeg'], 'width': 100, 'height': 50} for u in ('p/a', 'p/b')]
        asked = []

        def fetch(url, marks):
            asked.append((url, all(m in page for m in marks)))
            return page
        with core.new_ydl({'quiet': True}) as ydl:
            ie = ex.DouyinShareIE(ydl)
            with mock.patch.object(ex, 'page_fetch', fetch), mock.patch.object(ex, '_page_fails', 0):
                got = ie._images('123', images)
        self.assertEqual(asked, [('https://www.douyin.com/note/123', True)])
        self.assertEqual([bool(i.get('live')) for i in got], [False, True])
        info = ex.gallery_info({'id': '123', 'title': 'x'}, got)
        self.assertIn('1 段实况', core.gallery_summary(info))
        for pref, ratio in (('compat', '1080p'), ('best', 'default')):      # 看重兼容用 H.264，否则用原片；另一种做备用
            urls = core.gallery_files(info, True, None, pref)[2][1]
            self.assertTrue(urls[0].endswith('ratio=' + ratio) and 'video_id=v0200fg' in urls[0], urls)
            self.assertEqual(len(urls), 3)

    def test_give_up(self):
        """拿不到网页：照常只有图片；连着两次就歇半小时再试（软件可能在托盘里开好几天，不能一直不试）"""
        ex, n = core.yt().extractors, []
        images = [{'uri': 'p/a', 'url_list': ['https://p.com/a.jpeg']}]

        def fetch(url, marks):
            n.append(1)
            raise RuntimeError('浏览器打不开')
        with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl, \
                mock.patch.object(ex, 'page_fetch', fetch), mock.patch.object(ex, '_page_fails', 0), \
                mock.patch.object(ex, '_page_again', 0.0):
            ie = ex.DouyinShareIE(ydl)
            for _ in range(4):
                self.assertEqual(len(ie._images('123', images)), 1)
            self.assertEqual(len(n), 2)
            ex._page_again -= 1801
            ie._images('123', images)
            self.assertEqual(len(n), 3)


@needs('yt_dlp')
class DouyinEmptyPageTest(unittest.TestCase):
    """抖音分享页：常常先给几个没有数据的空页面，要多试几次；真的没有时说实话"""
    EMPTY = '<script>window._ROUTER_DATA = {"loaderData":{"video_(id)/page":{"isSpider":false}}}</script>'
    DATA = '<script>window._ROUTER_DATA = {"loaderData":{"video_(id)/page":{"videoInfoRes":%s}}}</script>'
    pace = None

    def fetch(self, pages):
        ex, asked = core.yt().extractors, []

        def page(_self, url, *a, **k):
            asked.append(url)
            return pages[min(len(asked), len(pages)) - 1]
        with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl, \
                mock.patch.object(ex.DouyinShareIE, '_download_webpage', page), mock.patch.object(ex.time, 'sleep'), \
                mock.patch.object(ex, '_douyin_visitor', {}), mock.patch.object(ex, '_douyin_pace', self.pace or ex._Pace(20, 4)):
            try:
                return ex.DouyinShareIE(ydl)._fetch_item('123'), len(asked)
            except Exception as e:  # noqa: BLE001
                return core.friendly_error(e)[0], len(asked)

    def test_retry(self):
        good = self.DATA % '{"item_list":[{"aweme_id":"123"}]}'
        self.assertEqual(self.fetch([self.EMPTY] * 5 + [good]), ({'aweme_id': '123'}, 6))
        msg, n = self.fetch([self.EMPTY])
        self.assertEqual(n, 8)
        self.assertIn('没有给出作品数据', msg)
        self.assertNotIn('已删除', msg)
        # 抖音明确说了没有这个作品：马上停，说原因
        self.assertEqual(self.fetch([self.EMPTY, self.DATA % '{"item_list":[],"filter_list":[{"detail_msg":"因作品权限或已被删除，无法观看"}]}']),
                         ('抖音未返回作品数据：因作品权限或已被删除，无法观看', 2))
        # 要求输验证码：马上停，别再请求
        msg, n = self.fetch(['<html><head><title>验证码中间页</title>'])
        self.assertEqual(n, 1)
        self.assertIn('人机验证', msg)

    def test_keep_visitor_id(self):
        """抖音第一次只发访客编号、不给数据：留着它，以后的作品（每次都是新的会话）请求一次就有"""
        ex, sent = core.yt().extractors, []
        good = self.DATA % '{"item_list":[{"aweme_id":"123"}]}'

        def page(ie, url, *a, **k):
            got = ie._get_cookies(url).get('ttwid')
            sent.append(got.value if got else '')
            ie._set_cookie('.iesdouyin.com', 'ttwid', got.value if got else '1%7Cabc%3D')
            return good if got else self.EMPTY
        with mock.patch.object(ex.DouyinShareIE, '_download_webpage', page), mock.patch.object(ex, '_douyin_pace', ex._Pace(20, 4)), \
                mock.patch.object(ex, '_douyin_visitor', {}):
            for _ in range(3):
                with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl:
                    self.assertEqual(ex.DouyinShareIE(ydl)._fetch_item('123'), {'aweme_id': '123'})
        self.assertEqual(sent, ['', '1%7Cabc%3D', '1%7Cabc%3D', '1%7Cabc%3D'])

    def test_stale_visitor_id(self):
        """留着的访客编号失效了（带着它一直没有数据）：自己换一个新的，不能一直解析不了"""
        ex, sent = core.yt().extractors, []
        good = self.DATA % '{"item_list":[{"aweme_id":"123"}]}'

        def page(ie, url, *a, **k):
            got = ie._get_cookies(url).get('ttwid')
            sent.append(got.value if got else '')
            if not got:
                ie._set_cookie('.iesdouyin.com', 'ttwid', 'new')
            return good if got and got.value == 'new' else self.EMPTY
        with mock.patch.object(ex.DouyinShareIE, '_download_webpage', page), mock.patch.object(ex.time, 'sleep'), \
                mock.patch.object(ex, '_douyin_pace', ex._Pace(20, 4)), mock.patch.object(ex, '_douyin_visitor', {'ttwid': 'old'}), \
                core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl:
            self.assertEqual(ex.DouyinShareIE(ydl)._fetch_item('123'), {'aweme_id': '123'})
            self.assertEqual(ex._douyin_visitor, {'ttwid': 'new'})
        self.assertEqual(sent, ['old'] * 4 + ['', 'new'])

    def test_short_link(self):
        """短链接转过去的那一页就有数据：不再请求第二次；不是作品的链接说清楚"""
        ex, asked = core.yt().extractors, []
        good = self.DATA % '{"item_list":[{"aweme_id":"123","desc":"标题","images":[{"uri":"a","url_list":["https://p.com/a.jpeg"]}]}]}'
        to = {'a': ('https://www.iesdouyin.com/share/note/123/?region=CN', good), 'b': ('https://www.iesdouyin.com/share/video/123/', self.EMPTY),
              'c': ('https://www.iesdouyin.com/share/user/MS4wLj', '<html></html>'),
              'd': ('https://www.iesdouyin.com/share/mix/detail/77/', '<html></html>')}

        def opened(_ie, url, *a, **k):
            asked.append(url)
            return to[url[-1]][1], types.SimpleNamespace(url=to[url[-1]][0])

        def again(_ie, url, *a, **k):
            asked.append(url)
            return good
        with mock.patch.object(ex.DouyinShareIE, '_download_webpage_handle', opened), mock.patch.object(ex.DouyinShareIE, '_download_webpage', again), \
                mock.patch.object(ex, '_douyin_pace', ex._Pace(20, 4)), mock.patch.object(ex, '_douyin_visitor', {}), mock.patch.object(ex, 'page_fetch', None), \
                core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl:
            ie = ex.DouyinShareIE(ydl)
            self.assertEqual(ie._real_extract('https://v.douyin.com/a')['id'], '123')
            self.assertEqual(len(asked), 1)
            self.assertEqual(ie._real_extract('https://v.douyin.com/b')['title'], '标题')
            self.assertEqual(len(asked), 3)
            with self.assertRaisesRegex(ex.ExtractorError, '不是作品'):
                ie._real_extract('https://v.douyin.com/c')
            self.assertEqual(ie._real_extract('https://v.douyin.com/d')['ie_key'], 'DouyinMix')

    def test_selected_work(self):
        from app import explain
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        ex = core.yt().extractors
        author = 'https://www.douyin.com/user/example'
        video = 'https://www.douyin.com/video/123'
        link = 'https://v.douyin.com/demo/'
        wrong = dict(aweme_id='111', desc='其他作品')
        target = dict(aweme_id='123', desc='目标作品')
        body = self.DATA % json.dumps(dict(item_list=[wrong, target]))
        self.assertEqual(explain.page_kind(author), 'user')
        self.assertFalse(ex.DouyinShareIE.suitable(author))
        self.assertFalse(ex.DouyinShareIE.suitable(author + '?aweme_id=123wrong'))
        self.assertIsNone(ex.DouyinShareIE.work_id(link + '?from=/video/111'))
        self.assertEqual(ex.DouyinShareIE.work_id(author + '?from=/video/111&modal_id=123'), '123')
        with core.new_ydl({'quiet': True, 'logger': core._Logger()}) as ydl, \
                mock.patch.object(ex, '_douyin_items', {}), mock.patch.object(ex, '_douyin_visitor', {}), \
                mock.patch.object(ex, '_douyin_pace', ex._Pace(20, 4)), mock.patch.object(b, '_core', core):
            ie = ex.DouyinShareIE(ydl)
            ie._extract_formats = lambda aid, _: [{'format_id': aid}]
            ie._download_webpage = mock.Mock(return_value=body)
            for url in [video, author + '?tab=post&modal_id=123', author + '?aweme_id=123',
                        'https://m.douyin.com/user/example?modal_id=123']:
                with self.subTest(url=url):
                    self.assertEqual(explain.page_kind(url), '')
                    self.assertTrue(ie.suitable(url))
                    text = f'复制打开抖音，看看这条作品 {url} 。'
                    self.assertEqual(core.extract_urls(text), [url])
                    self.assertEqual(json.loads(b.extract_urls(text)), [url])
                    ie._download_webpage_handle = mock.Mock(return_value=(body, types.SimpleNamespace(url=url)))
                    for entry in (url, link):
                        info = ie._real_extract(entry)
                        self.assertEqual((info['id'], info['title'], info['webpage_url']), ('123', '目标作品', video))
            with self.subTest('返回了其他视频'):
                only_other = self.DATA % json.dumps(dict(item_list=[wrong]))
                with self.assertRaisesRegex(ex.ExtractorError, '作品编号'):
                    ie._fetch_item('123', only_other)
            for landing in (author, 'https://www.iesdouyin.com/share/playlet/detail/99/'):
                ie._download_webpage_handle = mock.Mock(return_value=(body, types.SimpleNamespace(url=landing)))
                if landing == author:
                    with self.assertRaisesRegex(ex.ExtractorError, '不是作品'):
                        ie._real_extract(link)
                else:
                    self.assertEqual(ie._real_extract(link)['ie_key'], 'DouyinMix')

    def test_pace(self):
        """请求分享页：先放行一批，之后隔几秒一个；碰到验证页以后一阵子里不再请求"""
        ex = core.yt().extractors
        now, slept = [1000.0], []

        def sleep(sec):
            slept.append(round(sec, 3))
            now[0] += sec
        with mock.patch.object(ex.time, 'monotonic', lambda: now[0]), mock.patch.object(ex.time, 'sleep', sleep):
            pace = ex._Pace(5, 4)
            for _ in range(8):
                pace.wait()
            self.assertEqual(slept, [4, 4, 4])
            now[0] += 12                        # 歇了一会儿：攒下几次，又能连着来
            for _ in range(4):
                pace.wait()
            self.assertEqual(slept, [4, 4, 4, 4])
        self.pace = ex._Pace(20, 4)
        good = self.DATA % '{"item_list":[{"aweme_id":"123"}]}'
        self.assertEqual(self.fetch(['<title>验证码中间页</title>'])[1], 1)
        msg, n = self.fetch([good])
        self.assertEqual(n, 0)
        self.assertIn('人机验证', msg)
        self.pace.blocked -= ex._Pace.REST
        self.assertEqual(self.fetch([good])[1], 1)

    def test_queue(self):
        """抖音单独排队，别的网站不用等；卡片移除了就不解析；没料到的错误也要有结果"""
        ex = core.yt().extractors
        with mock.patch.dict(ex._douyin_items, {'7': (time.time(), {'aweme_id': '7'})}, clear=True):
            self.assertEqual([core.needs_queue(u) for u in (
                'https://v.douyin.com/AbCdEfGhIjK/', 'https://www.douyin.com/video/123', 'https://www.douyin.com/user/a?modal_id=123',
                'https://www.douyin.com/video/7', 'https://www.douyin.com/collection/123', 'https://www.bilibili.com/video/BV1GJ411x7h7')],
                [True, True, True, False, False, False])
        hold, seen, done = threading.Event(), [], threading.Semaphore(0)

        def run(_self, url, on_result, on_error, *a):
            seen.append(url)
            if 'douyin' in url:
                hold.wait(10)
            if 'bad' in url:
                raise ValueError('没料到')
            on_result(url, None)
        parser, errors, texts, gone = core.Parser(core_settings, lambda *a: None), [], [], set()

        def add(url):
            parser.submit(url, lambda *a: done.release(), lambda u, msg, raw: (errors.append((u, msg)), done.release()),
                          on_status=lambda u, t: texts.append((u[-1], t)), wanted=lambda: url not in gone)
        with mock.patch.object(core.Parser, '_run', run):
            dy = [f'https://www.douyin.com/video/{i}' for i in range(1, 7)]
            for u in dy + ['https://a.com/1', 'https://a.com/bad']:
                add(u)
            self.assertTrue(done.acquire(timeout=5) and done.acquire(timeout=5))        # 抖音还卡着，别的已经好了
            self.assertEqual([u for u, _ in errors], ['https://a.com/bad'])
            gone.update(dy[3:])
            hold.set()
            for _ in range(3):
                self.assertTrue(done.acquire(timeout=5))
            parser.slow.shutdown()
        self.assertEqual([u for u in seen if 'douyin' in u], dy[:3])
        self.assertEqual([t for k, t in texts if k == '1' and t != ''], ['排队中（抖音不能解析得太快）'])
        self.assertEqual(texts[-1], ('3', ''))

    def test_known_items(self):
        """合集列表里已经有视频的全部信息：公开免费的直接用，不再请求分享页"""
        ex = core.yt().extractors

        def item(aid, **kw):
            return {'aweme_id': aid, 'desc': '第一集', 'author': {'nickname': '作者', 'avatar': 'x' * 9999}, 'statistics': {'digg_count': 5},
                    'series_paid_info': {'series_paid_status': 0, 'item_price': 0}, 'status': {'is_delete': False, 'private_status': 0},
                    'video': {'play_addr': {'uri': 'v0200', 'url_list': []}, 'width': 1440, 'height': 1080, 'bit_rate': ['x'] * 99}, **kw}
        with mock.patch.dict(ex._douyin_items, clear=True):
            for a in (item('1'), item('2', series_paid_info={'series_paid_status': 1, 'item_price': 990}), item('3', status={'private_status': 1}),
                      item('4', is_charge_series=1), item('5', video={'vid': 'v2800'}), item('6', video={}, images=[{'uri': 'p/a', 'url_list': ['https://p/a.jpeg']}])):
                ex._keep_douyin_item(a)
            self.assertEqual(sorted(ex._douyin_items), ['1', '6'])
            self.assertLess(len(json.dumps(ex._douyin_items['1'][1])), 600)
            with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl, \
                    mock.patch.object(ex.DouyinShareIE, '_download_webpage', side_effect=AssertionError('不该请求分享页')):
                got = ex.DouyinShareIE(ydl)._fetch_item('1')
                self.assertEqual((got['author'], got['video']['play_addr']['uri']), ({'nickname': '作者'}, 'v0200'))
                with mock.patch.object(ex.time, 'time', return_value=time.time() + 7 * 3600), self.assertRaises(AssertionError):
                    ex.DouyinShareIE(ydl)._fetch_item('1')          # 放太久：图片地址可能过期了，重新去取

    def test_mp4_info_range(self):
        """画面信息不在文件开头 64 KB 里时，还要取哪一段"""
        rng = core.yt().extractors.mp4_info_range

        def box(kind, n, size=None):
            return struct.pack('>I4s', size or n, kind) + b'\0' * (n - 8)
        ftyp = box(b'ftyp', 32)
        self.assertEqual(rng(ftyp + box(b'moov', 65536 - 32, 209951), 20644366), (65536, 209982))      # 声音的表很长
        self.assertEqual(rng(ftyp + box(b'free', 8) + box(b'mdat', 1000, 5000), 9040), (5040, 9039))      # moov 在最后
        self.assertIsNone(rng(ftyp + box(b'moov', 500) + box(b'mdat', 100, 5000), 9999))
        self.assertIsNone(rng(ftyp + box(b'mdat', 100, 5000), 5032))        # 后面没有了
        self.assertIsNone(rng(b'\0' * 64, 1000))
        self.assertIsNone(rng(b'', None))

    def test_cover(self):
        """封面取最好的一张：作者传的原图 > 没裁过的截图 > 裁成 300×400 的；会动的不要"""
        pick = core.yt().extractors.DouyinShareIE._cover
        img = lambda uri, url: {'uri': uri, 'url_list': [url]}        # noqa: E731
        small, big, moving, shot = 'https://p/a~c5_300x400.jpeg', 'https://p/obj/a', 'https://p/obj/m', 'https://p/o~tplv-dy-360p.jpeg'
        self.assertEqual(pick({'cover': img('a', small), 'dynamic_cover': img('a', big), 'origin_cover': img('o', shot)}), big)
        self.assertEqual(pick({'cover': img('a', small), 'dynamic_cover': img('m', moving), 'origin_cover': img('o', shot)}), shot)
        self.assertEqual(pick({'cover': img('a', 'https://p/a~540.webp'), 'dynamic_cover': img('m', moving), 'origin_cover': img('o', shot)}), 'https://p/a~540.webp')
        self.assertEqual(pick({'cover': img('a', small)}), small)
        self.assertEqual(pick({'origin_cover': img('o', shot)}), shot)
        self.assertIsNone(pick({}))

    def test_batch_probe_recovers_original(self):
        import io
        ex = core.yt().extractors
        ie = ex.DouyinShareIE(mock.Mock())
        made = []
        source = dict(width=3840, height=2160, play_addr={'uri': 'v'})
        frames = [b'<html>not media</html>', b'', b'good']

        class Reply(io.BytesIO):
            status = 206
            url = 'https://media.invalid/orig.mp4'
            headers = {'Content-Range': 'bytes 0-65535/300000'}
            limited = False

            def read(self, count=-1):
                self.limited = 0 < count <= 65536
                return super().read(count)

        def request(req, *args, **kw):
            if 'ratio=default' in req.url:
                data = frames.pop(0)
            elif '1080p' in req.url:
                data = b'low'
            else:
                return False
            r = Reply((b'\0\0\0\x18ftypisom' + data).ljust(65536, b' ') if data in (b'good', b'low') else data)
            made.append(r)
            return r

        with mock.patch.object(ie, '_request_webpage', request), mock.patch.object(ex, 'probe_mp4_header',
                lambda data: (3840, 2160, 'h265') if b'good' in data else (1920, 1080, 'h264')):
            got = ie._extract_formats('1', source)
        self.assertEqual([(f['format_id'], f['height']) for f in got], [('1080p', 1080), ('original', 2160)])
        self.assertTrue(all(r.closed and r.limited for r in made))
        self.assertEqual(got[-1]['vd_verified_url'], Reply.url)

    def test_original_reply_is_a_lower_rendition(self):
        import io
        ex = core.yt().extractors
        ie = ex.DouyinShareIE(mock.Mock())
        def request(req, *args, **kw):
            if 'ratio=default' not in req.url:
                return False
            resp = io.BytesIO(b'0000ftyp' + answers.pop(0))
            resp.status, resp.headers, resp.url = 200, {'Content-Length': '10'}, 'https://media.invalid/file'
            return resp
        source = dict(width=3840, height=2160, play_addr={'uri': 'v'})
        with mock.patch.object(ie, '_request_webpage', request), mock.patch.object(ex, 'probe_mp4_header',
                lambda data: (3840, 2160, 'h265') if data.endswith(b'hi') else (1920, 1080, 'h264')):
            answers = [b'lo', b'hi']
            f, = ie._extract_formats('1', source)
            self.assertEqual(f['height'], 2160)
            answers = [b'lo', b'lo']
            f, = ie._extract_formats('1', source)
            self.assertEqual(f['height'], 1080)
            self.assertFalse(f['format_note'])
            self.assertIn('原画未确认', core.build_options({'formats': [f]})[0].label)


    def test_default_does_not_keep_wrong_address(self):
        ex = core.yt().extractors
        ie = ex.DouyinShareIE()
        ie._probe = lambda aid, url, ratio, side: (8, b'x', None) if ratio in ('1080p', 'default') else (None, b'', None)
        with mock.patch.object(ex, 'probe_mp4_header', return_value=(1920, 1080, 'h264')):
            f, = ie._extract_formats('1', dict(play_addr={'uri': 'v'}))
        self.assertIn('ratio=default', f['url'])

    def test_no_more_requests_when_blocked(self):
        ex = core.yt().extractors
        pace = ex._Pace(1, 4)
        pace.wait()
        with self.assertRaises(ex.ExtractorError):
            pace.captcha(found=True)
        with mock.patch.object(ex.time, 'sleep') as wait, self.assertRaises(ex.ExtractorError):
            pace.wait()
        wait.assert_not_called()


    def test_which_is_original(self):
        """ratio=default 比别的档都好才叫「原画」（实测有的视频给的是 720p 的省流量版）"""
        ex = core.yt().extractors
        small, mid, big = (1440, 1080, 'h264', 45 << 20), (960, 720, 'h264', 30 << 20), (1440, 1080, 'h264', 494 << 20)

        def rows(**by_ratio):
            with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl, \
                    mock.patch.object(ex.DouyinShareIE, '_probe', lambda _s, _a, _u, ratio, _side: (lambda v: (v[3], v[:3], None) if v else (None, b'', None))(by_ratio.get('r' + ratio))), \
                    mock.patch.object(ex, 'probe_mp4_header', lambda head: head):
                return [(f['format_id'], f['format_note']) for f in ex.DouyinShareIE(ydl)._extract_formats('1', {'play_addr': {'uri': 'v'}})]
        self.assertEqual(rows(r720p=mid, r1080p=small, rdefault=big), [('720p', None), ('1080p', None), ('original', '原画')])
        self.assertEqual(rows(r720p=mid, r1080p=small, rdefault=small), [('720p', None), ('original', '原画')])      # 同一个文件
        self.assertEqual(rows(r720p=mid, r1080p=small, rdefault=(960, 720, 'h265', 15 << 20)), [('720p', None), ('1080p', None), ('default', None)])
        self.assertEqual(rows(r720p=mid, r1080p=small, rdefault=(1440, 1080, 'h265', 15 << 20)), [('720p', None), ('1080p', None), ('default', None)])
        self.assertEqual(rows(rdefault=mid), [('original', '原画')])

    def test_original_is_separate(self):
        """「原画」和同分辨率的网页版各列一行"""
        fmt = {'ext': 'mp4', 'vcodec': 'h264', 'acodec': 'aac', 'width': 1440, 'height': 1080}
        info = {'duration': 230, 'extractor_key': 'DouyinShare', 'formats': [
            {**fmt, 'format_id': '720p', 'url': 'a', 'width': 960, 'height': 720, 'filesize': 32 << 20},
            {**fmt, 'format_id': '1080p', 'url': 'b', 'filesize': 43 << 20}, {**fmt, 'format_id': 'original', 'format_note': '原画', 'url': 'c', 'filesize': 494 << 20}]}
        self.assertEqual([o.format for o in core.build_options(info) if o.kind == 'video'], ['original', '1080p', '720p'])


@needs('yt_dlp')
class WeixinChannelsTest(unittest.TestCase):
    """视频号：分享链接 → 元宝给观看凭证 → 播放网页的接口给视频地址"""
    LINK = 'https://weixin.qq.com/sph/AbCdEf123'
    PLAY = 'https://channels.weixin.qq.com/finder-preview/pages/feed?entry_card_type=48&token=TOKEN%2B1&eid=export%2FabcDEF'
    FEED = {'description': '第一行\n第二行 #话题', 'createtime': 1795313226, 'favCountFmt': '2.9万', 'likeCountFmt': '3115',
            'commentCountFmt': '10万+', 'coverUrl': 'https://finder.video.qq.com/cover', 'picInfo': [],
            'h264VideoInfo': {'videoUrl': 'https://finder.video.qq.com/v?c=264'}, 'h265VideoInfo': {'videoUrl': 'https://finder.video.qq.com/v?c=265'}}

    @staticmethod
    def head(codec):
        import struct
        mvhd = b'\0\0\0\x6cmvhd' + bytes(4) + struct.pack('>IIII', 0, 0, 1000, 14397)
        tkhd = b'\0\0\0\x5ctkhd' + bytes(40) + struct.pack('>ii', 0x10000, 0) + bytes(28) + struct.pack('>II', 576 << 16, 1024 << 16)
        return mvhd + tkhd + b'\0\0\0\x60stsd' + bytes(8) + b'\0\0\0\x50' + codec

    def run_ie(self, url=LINK, feed=None, token='x', yuanbao=None, codecs=('h264', 'h265')):
        asked = []

        def download_json(ie, url, video_id, note=None, data=None, headers=None, **kw):
            body = json.loads(data)
            asked.append((url, body, headers))
            if 'yuanbao' in url:
                return yuanbao if yuanbao is not None else {'code': 0, 'data': {'playable_url': self.PLAY}}
            return {'data': {'authorInfo': {'nickname': '作者'}, 'feedInfo': self.FEED if feed is None else feed}, 'errCode': 0}

        def request_webpage(ie, url, video_id, note=None, errnote=None, fatal=True, headers=None, **kw):
            codec = 'h' + url[-3:]
            if codec not in codecs:
                return False
            return types.SimpleNamespace(headers={'Content-Range': 'bytes 0-65535/1084591'},
                                         read=lambda n: self.head({'h264': b'avc1', 'h265': b'hvc1'}[codec]))
        ex = core.yt().extractors
        with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl:
            ie = ex.WeixinChannelsIE(ydl)
            if token:
                ie._set_cookie('.tencent.com', 'hy_token', token)
            with mock.patch.object(ex.WeixinChannelsIE, '_download_json', download_json), \
                    mock.patch.object(ex.WeixinChannelsIE, '_request_webpage', request_webpage):
                return ie._real_extract(url), asked

    def test_video(self):
        info, asked = self.run_ie()
        self.assertEqual(asked[0][1], {'type': 'video_channel_url', 'url': self.LINK, 'scene': 1})
        self.assertEqual(asked[1][1], {'baseReq': {'generalToken': 'TOKEN+1'}, 'exportId': 'export/abcDEF'})
        self.assertTrue(asked[1][2]['Referer'].startswith('https://channels.weixin.qq.com/'))       # 不带来源页就是 401
        self.assertEqual((info['title'], info['uploader'], info['like_count'], info['comment_count'], info['duration'], info['webpage_url']),
                         ('第一行 第二行 #话题', '作者', 29000, 100000, 14.397, self.LINK))
        self.assertEqual([(f['format_id'], f['width'], f['height'], f['vcodec'], f['filesize']) for f in info['formats']],
                         [('h264', 576, 1024, 'h264', 1084591), ('h265', 576, 1024, 'h265', 1084591)])
        # 换一个人分享（短码不同）：还是同一个视频
        self.assertEqual(self.run_ie('https://channels.weixin.qq.com/finder-preview/pages/sph?id=ZZZ999')[0]['id'], info['id'])
        # 元宝给的播放网页地址直接粘贴：不用再问元宝，也不用登录
        info, asked = self.run_ie(self.PLAY, token='')
        self.assertEqual(len(asked), 1)
        self.assertEqual([f['format_id'] for f in self.run_ie(codecs=('h264',))[0]['formats']], ['h264'])       # H.265 列了地址却没有文件

    def test_pictures(self):
        info, _ = self.run_ie(feed={'mediaType': 2, 'description': '', 'picInfo': [{'url': 'https://finder.video.qq.com/1'}, {'url': 'https://finder.video.qq.com/2'}]})
        self.assertEqual((len(info['vd_gallery']), info['title']), (2, '作者的作品'))

    def test_errors(self):
        from app import site_login
        for kw, login, word in (({'token': ''}, True, '第一次解析'), ({'yuanbao': {'error': {'code': '20000'}}}, True, '过期'),
                                ({'yuanbao': {'code': 9, 'msg': '请求太频繁'}}, False, '请求太频繁'),
                                ({'yuanbao': {'data': {'playable_url': ''}}}, False, '没有找到'), ({'feed': {}}, False, '没有返回'),
                                ({'url': 'https://channels.weixin.qq.com/web/pages/feed?eid=export/x'}, False, '复制链接')):
            with self.assertRaises(Exception) as cm:
                self.run_ie(**kw)
            self.assertIn(word, str(cm.exception))
            self.assertEqual(core.needs_login(str(cm.exception)), login, kw)
        self.assertEqual(site_login.for_url(self.LINK).key, 'tencent.com')
        self.assertNotEqual((site_login.for_url('https://weixin.qq.com/') or site_login.SITES[0]).key, 'tencent.com')


class XiaoHongShuLinkTest(unittest.TestCase):
    """小红书 App 分享出来的短链接换过域名（xhslink.com → xhslink.cn）：都要认，不然会一路跳到登录页，报「暂不支持这个网站」"""

    def test_short_links(self):
        from app.extractors import XiaoHongShuNoteIE as IE
        note = '65f0a1b2c3d4e5f607182930'
        for url in ('https://xhslink.com/AbCdEf', 'http://xhslink.com/a/AbCdEfGh', 'https://xhslink.cn/o/AbCdEfGhIjK', 'https://www.xhslink.cn/m/Ab-Cd_1',
                    f'https://www.xiaohongshu.com/explore/{note}', f'https://www.xiaohongshu.com/discovery/item/{note}?xsec_token=x'):
            self.assertTrue(IE.suitable(url), url)
        for url in ('https://xhslink.com/', 'https://xhslink.cn.evil.com/o/a', 'https://xhslink.net/o/a', 'https://www.xiaohongshu.com/explore'):
            self.assertFalse(IE.suitable(url), url)


class TelegramRoutingTest(unittest.TestCase):
    """Telegram 链接交给 Telegram 部分（不交给视频解析）；文件夹名、卡片的键。"""

    def test_tg_urls(self):
        from app import tg as tg_ui
        for u in ('https://t.me/zsygr222', 'https://t.me/zsygr222/3894', 't.me/s/durov/1', 'https://telegram.me/x_y',
                  'https://t.me/+AbCdEfGhIjKl', 'https://t.me/joinchat/AbCdEfGhIjKl', 'https://t.me/c/123/45'):
            self.assertTrue(tg_ui.is_tg_url(u), u)
        for u in ('https://t.me/addstickers/abc', 'https://t.me/share/url?url=x', 'https://www.youtube.com/watch?v=1',
                  'https://example.com/t.me/x'):
            self.assertFalse(tg_ui.is_tg_url(u), u)
        self.assertTrue(tg_ui.has_tg_link('这是频道：https://t.me/zsygr222（51w订阅者）'))
        self.assertFalse(tg_ui.has_tg_link('https://b23.tv/abc'))
        # 粘贴的整段文字里，Telegram 链接不能被当成视频链接去解析
        urls = [u for u in core.extract_urls('看 https://t.me/zsygr222/3894 和 https://b23.tv/abc') if not tg_ui.is_tg_url(u)]
        self.assertEqual(urls, ['https://b23.tv/abc'])

    def test_keys_and_dir_names(self):
        from app import tg as tg_ui
        self.assertEqual(tg_ui.link_key({'username': 'ZsyGR222'}), 'u:zsygr222/0')
        self.assertEqual(tg_ui.link_key({'username': 'a', 'post': 5}), 'u:a/5')
        self.assertEqual(tg_ui.link_key({'channel': 42}), 'c:42/0')
        self.assertEqual(tg_ui.safe_dir_name('a/b:c*?.'), 'a b c')
        self.assertEqual(tg_ui.safe_dir_name('CON'), '_CON')
        self.assertEqual(tg_ui.safe_dir_name(''), 'Telegram 频道')
        self.assertEqual(len(tg_ui.safe_dir_name('长' * 100)), 60)

    def test_history_has_telegram_section(self):
        from app import history
        h = history.History(os.path.join(_TMP, 'tg-history.db'))
        names = {s['name'] for s in h.sections() if s.get('builtin')}
        self.assertIn('Telegram', names)
        h.add_parse(history.PAN, 'tg:123', '某频道', 'Telegram', '', 'https://t.me/x', '视频 3', 3, 0)
        sec = next(s for s in h.sections() if s.get('platform') == 'telegram')
        self.assertTrue(any(r['pkey'] == 'tg:123' for r in h.parses(section=sec['id'])))
        # 从 2.5.x（数据库版本 4，没有 Telegram 分区）升级：打开时补上
        h.conn.execute("DELETE FROM sections WHERE platform='telegram'")
        h.conn.execute('PRAGMA user_version=4')
        h.conn.commit()
        h.conn.close()
        h = history.History(os.path.join(_TMP, 'tg-history.db'))
        self.assertTrue(any(s.get('platform') == 'telegram' for s in h.sections()))
        h.conn.close()


def core_pan_url(url):
    from app import pan
    return pan.is_pan_url(url)


class BiliSeasonPagesTest(unittest.TestCase):
    """B站 合集里某一集有分P时展开（1-8）"""

    def test_expand_multi_page_episode(self):
        from app import collection
        eps = [
            {'bvid': 'BV1aaaaaaaaa', 'title': '第一集', 'arc': {'duration': 60}, 'pages': [{'page': 1, 'part': 'x', 'duration': 60}]},
            {'bvid': 'BV1bbbbbbbbb', 'title': '第二集', 'pages': [{'page': 1, 'part': '上', 'duration': 30},
                                                                {'page': 2, 'part': '下', 'duration': 40}]},
        ]
        entries = collection._season_entries(eps)
        self.assertEqual([e['id'] for e in entries], ['BV1aaaaaaaaa', 'BV1bbbbbbbbb_p1', 'BV1bbbbbbbbb_p2'])
        self.assertNotIn('group', entries[0])
        self.assertEqual(entries[2]['group'], '第二集')
        self.assertEqual((entries[2]['no'], entries[2]['p']), (2, 2))
        self.assertEqual(entries[2]['url'], 'https://www.bilibili.com/video/BV1bbbbbbbbb/?p=2')
        col = {'kind': '合集', 'entries': entries, 'current': 2, 'episodes': 2}
        self.assertEqual(collection.position(col), '2/2 · P2')
        col['current'] = 0
        self.assertEqual(collection.position(col), '1/2')
        col['current'] = -1
        self.assertEqual(collection.position(col), '2 个')

    def test_page_from_short_link(self):
        from app import collection
        self.assertEqual(collection._page_of('https://b23.tv/abc', {'id': 'BV1MAaP6zEtP_p4'}), '4')
        self.assertEqual(collection._page_of('https://b23.tv/abc', {'webpage_url': 'https://www.bilibili.com/video/BV1/?p=3'}), '3')
        self.assertEqual(collection._page_of('https://www.bilibili.com/video/BV1/?p=2', {'id': 'BV1_p9'}), '2')
        self.assertEqual(collection._page_of('https://b23.tv/abc', {}), '1')


@needs('yt_dlp')
class DouyinMixTest(unittest.TestCase):
    """抖音合集 / 短剧（3-4）：模拟接口返回，不联网"""

    def _ie(self, pages):
        from app.extractors import DouyinMixIE
        import yt_dlp
        ie = DouyinMixIE(yt_dlp.YoutubeDL({'quiet': True}))
        calls = []

        def fake_json(url, vid, note=None, headers=None, query=None, fatal=True, **kw):
            calls.append((url, dict(query or {})))
            if url.endswith('/mix/detail/'):
                return {'mix_info': {'mix_name': '求生之路版', 'desc': '简介', 'author': {'nickname': '作者'},
                                     'statis': {'updated_to_episode': 3}}}
            if url.endswith('/playlet/detail/'):
                return {'playlet_info': {'playlet_name': '合集 · 丝丝小课堂', 'total_episode': 2}}
            return pages[int((query or {}).get('cursor', 0))]
        ie._download_json = fake_json
        return ie, calls

    def test_mix_pages(self):
        a = lambda i, d=1000: {'aweme_id': str(i), 'desc': f'第{i}个\n #标签', 'duration': d}  # noqa: E731
        pages = {0: {'aweme_list': [a(11), a(12)], 'cursor': 2, 'has_more': 1,
                     'item_id_to_episode': '{"11": 1, "12": 2}'},
                 2: {'aweme_list': [a(12), a(13, 0)], 'cursor': 4, 'has_more': 0, 'item_id_to_episode': '{"13": 3}'}}
        ie, calls = self._ie(pages)
        info = ie._real_extract('https://www.iesdouyin.com/share/mix/detail/76/?schema_type=24')
        self.assertEqual((info['_type'], info['title'], info['vd_kind'], info['uploader']), ('playlist', '求生之路版', '合集', '作者'))
        es = info['entries']
        self.assertEqual([e['id'] for e in es], ['11', '12', '13'])            # 翻页时重复的那个只留一次
        self.assertEqual([e['episode_number'] for e in es], [1, 2, 3])
        self.assertEqual(es[0]['url'], 'https://www.douyin.com/video/11')
        self.assertEqual((es[0]['title'], es[0]['duration']), ('第11个 #标签', 1.0))
        self.assertIsNone(es[2]['duration'])
        self.assertEqual([q.get('cursor') for u, q in calls if 'mix/aweme' in u], [0, 2])
        from app import collection
        col = collection.from_playlist(info)
        self.assertEqual((col['kind'], col['uploader'], [e.get('no') for e in col['entries']]), ('合集', '作者', [1, 2, 3]))

    def test_playlet_and_cursor_guard(self):
        pages = {0: {'aweme_list': [{'aweme_id': '5', 'desc': 'x', 'playlet_info': {'statis': {'current_episode': 1}}}],
                     'cursor': 0, 'has_more': True}}       # 游标不前进：不能死循环
        ie, calls = self._ie(pages)
        info = ie._real_extract('https://www.iesdouyin.com/share/playlet/detail/99/')
        self.assertEqual((info['title'], info['vd_kind'], len(info['entries'])), ('丝丝小课堂', '短剧', 1))
        self.assertEqual(info['entries'][0]['episode_number'], 1)
        self.assertEqual(len([u for u, q in calls if 'item/list' in u]), 1)

    def drama(self):
        from app import collection
        items = [dict(aweme_id=str(700 + n), desc='同一文案', playlet_info={'statis': {'current_episode': n}})
                 for n in (85, 1, 84)]
        ie, _ = self._ie({0: {'aweme_list': items}})
        pl = ie._real_extract('https://www.iesdouyin.com/share/playlet/detail/99/')
        pl['playlist_count'] = 85
        return collection.from_playlist(pl)

    def test_playlet_titles(self):
        from app import collection
        col = self.drama()
        self.assertEqual([e['title'] for e in col['entries']], ['第85集 同一文案', '第01集 同一文案', '第84集 同一文案'])
        self.assertEqual(col['episodes'], 85)
        self.assertEqual(collection.playlet_title('某剧 第84集 特别篇', 84, 85), '第84集 某剧 特别篇')
        self.assertEqual(collection.playlet_title('第2集 大结局', 2, 105), '第002集 大结局')
        self.assertLess(collection.playlet_title('剧', 2, 85), collection.playlet_title('剧', 10, 85))
        sparse = [dict(id=str(i), url=f'https://www.douyin.com/video/{i}', title='剧', episode_number=i)
                  for i in (2, 10, 102)]
        entries = collection.from_playlist(dict(vd_kind='短剧', entries=sparse))['entries']
        self.assertEqual([e['title'] for e in entries], ['第002集 剧', '第010集 剧', '第102集 剧'])
        for kind, no in [('合集', 7), ('短剧', 0), ('短剧', None), ('播放列表', 99)]:
            entry = dict(id='701', title='原文', url='https://www.douyin.com/video/701', episode_number=no)
            e, = collection.from_playlist(dict(vd_kind=kind, entries=[entry]))['entries']
            self.assertNotIn('playlet', e)
            self.assertEqual(e['title'], '原文')

    def test_single_playlet(self):
        from app.extractors import DouyinShareIE
        import yt_dlp
        ie = DouyinShareIE(yt_dlp.YoutubeDL({'quiet': True}))
        ie._extract_formats = lambda *a: []
        for aid, no, expected in [('701', 1, '第01集 原文'), ('789', 1, '原文'), ('701', None, '原文')]:
            ie._fetch_item = lambda *_: dict(aweme_id=aid, desc='原文', playlet_info={
                'statis': {'current_episode': no}, 'total_episode': 85})
            self.assertEqual(ie._real_extract('https://www.douyin.com/video/701')['title'], expected)

    @needs('PySide6')
    def test_choose_playlet(self):
        from app import results_page as page
        col = self.drama()
        for auto, indices in [(True, (2, 0)), (False, (1,))]:
            host = mock.Mock(rows={}, fresh=False)
            host._submit_urls = types.MethodType(page.ResultsPage._submit_urls, host)
            def new(url, at):
                host.rows[at] = page.ResultRow(at, url)
                return at
            host._new_row = new
            with mock.patch.object(page, 'EpisodeDialog') as dlg, mock.patch.object(page, 'QTimer'):
                dlg.return_value.selected = [col['entries'][i] for i in indices]
                dlg.return_value.auto_download = auto
                page.ResultsPage._choose_episodes(host, col)
            self.assertEqual(len(host.rows), len(indices))
            for token, row in host.rows.items():
                aid = row.url.split('/')[-1]
                info = dict(id=aid, title='同一文案', webpage_url=row.url, extractor_key='DouyinShare')
                video = core.ParsedVideo(row.url, info, info['title'], '抖音', 1, '', [])
                page.ResultsPage._on_parsed(host, token, video)
                expected = f'第{int(aid) - 700:02}集 同一文案'
                self.assertEqual((video.title, video.info['title']), (expected, expected))
                self.assertEqual(host._record_parse.call_args.args[2], expected)
            self.assertEqual(host._download_row.call_count, len(indices) if auto else 0)

    def test_phone_playlet(self):
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        import parse_results
        from app.history import History
        h = History(':memory:')
        self.addCleanup(h.conn.close)
        e = self.drama()['entries'][2]
        info = dict(id=e['id'], title='同一文案', webpage_url=e['url'], extractor_key='DouyinShare',
                    formats=[dict(format_id='v', url='http://127.0.0.1:9/v', ext='mp4', vcodec='avc1', height=720)])
        with mock.patch.object(b, '_core', core), mock.patch.object(b, '_history', h), \
                mock.patch.object(b, '_settings', core_settings), mock.patch.object(core, 'extract', return_value=info):
            hint = json.dumps(e.get('playlet') or {})
            r = json.loads(b.parse(e['url'], False, None, hint))
            self.addCleanup(parse_results.release_result, r['key'])
            self.assertEqual(r['title'], '第84集 同一文案')
            self.assertEqual(parse_results.video(r['key'])[0]['title'], r['title'])
            self.assertEqual(h.parses()[0]['title'], r['title'])
            b.history_add(r['key'], r['options'][0]['choice'], 'content://test/84', 100)
            self.assertEqual(h.recent()[0]['title'], r['title'])
            info['id'] = '785'
            self.assertIn('error', json.loads(b.parse(e['url'], False, None, hint)))

    def test_empty_mix(self):
        from yt_dlp.utils import ExtractorError
        ie, _ = self._ie({0: {'aweme_list': [], 'has_more': 0}})
        with self.assertRaises(ExtractorError):
            ie._real_extract('https://www.douyin.com/collection/76')

    def test_urls(self):
        from app.extractors import DouyinMixIE, DouyinShareIE
        self.assertTrue(DouyinMixIE.suitable('https://www.iesdouyin.com/share/mix/detail/7617836893459204122/?a=1'))
        self.assertTrue(DouyinMixIE.suitable('https://www.iesdouyin.com/share/playlet/detail/7672675170637350912/'))
        self.assertTrue(DouyinMixIE.suitable('https://www.douyin.com/collection/7617836893459204122'))
        self.assertFalse(DouyinMixIE.suitable('https://www.douyin.com/video/7585423646034873642'))
        self.assertTrue(DouyinShareIE.suitable('https://www.douyin.com/video/7585423646034873642'))

    def test_video_in_mix_chip(self):
        from app import collection
        info = {'extractor_key': 'DouyinShare', 'id': '12',
                'douyin_mix': {'id': '76', 'title': '求生之路版', 'no': 2, 'total': 120}}
        col = collection.probe(info, 'https://v.douyin.com/x/', None)
        self.assertEqual((col['kind'], col['entries'], col['lazy']),
                         ('合集', None, 'https://www.iesdouyin.com/share/mix/detail/76/'))
        self.assertEqual(collection.position(col), '2/120')
        # 点「选集」时才读整个合集，读完按 ID 找到当前这集
        flat = {'title': '求生之路版', 'vd_kind': '合集',
                'entries': [{'url': f'https://www.douyin.com/video/{i}', 'id': str(i), 'episode_number': i - 10}
                            for i in (11, 12, 13)]}
        collection.load_lazy(col, lambda u: flat)
        self.assertEqual((col['current'], collection.position(col)), (1, '2/120'))
        self.assertIsNone(collection.probe({'extractor_key': 'DouyinShare', 'id': '1'}, 'u', None))
        self.assertEqual(collection.position({'kind': '频道视频', 'entries': None}), '')


class AndroidMultiVideoTest(unittest.TestCase):
    """手机版：一个链接里有好几个完整的视频（一条推文里的几个视频 / 动图）要直接变成几个解析结果，
    不能再弹出一个点了也解析不出来的选集；YouTube 播放列表这种只有地址的照旧弹选集"""

    def test_full_entries_become_videos(self):
        sys.path.insert(0, BRIDGE)
        import android_bridge as b

        class _Ydl:
            @staticmethod
            def sanitize_info(info, remove=False):
                return dict(info)

        class _Core:
            @staticmethod
            def yt():
                return type('yt', (), {'YoutubeDL': _Ydl})

            @staticmethod
            def platform_name(info):
                return 'YouTube'

        saved = (b._core, b._video_result)
        b._core = _Core
        b._video_result = lambda info, url, s, logger, probe=True: {'key': info['id'], 'probe': probe}
        try:
            tweet = {'title': '推文', 'entries': [
                {'id': 'a', 'url': 'https://video.twimg.com/tweet_video/a.mp4', 'formats': [{'ext': 'mp4'}]},
                {'id': 'b', 'url': 'https://video.twimg.com/tweet_video/b.mp4', 'formats': [{'ext': 'mp4'}]},
                None]}
            r = b._playlist_result(tweet, 'https://x.com/u/status/1', None, None)
            self.assertEqual([v['key'] for v in r['videos']], ['a', 'b'])
            self.assertFalse(any(v['probe'] for v in r['videos']))     # 每个视频不再去查所属合集
            self.assertNotIn('playlist', r)
            flat = {'title': '播放列表', 'entries': [
                {'_type': 'url', 'id': 'v1', 'url': 'https://www.youtube.com/watch?v=v1', 'ie_key': 'Youtube'},
                {'_type': 'url', 'id': 'v2', 'url': 'https://www.youtube.com/watch?v=v2', 'ie_key': 'Youtube'}]}
            r = b._playlist_result(flat, 'https://www.youtube.com/playlist?list=x', None, None)
            self.assertNotIn('videos', r)
            self.assertEqual([e['url'] for e in r['playlist']['entries']],
                             ['https://www.youtube.com/watch?v=v1', 'https://www.youtube.com/watch?v=v2'])
            self.assertIn('error', b._playlist_result({'entries': []}, 'u', None, None))
        finally:
            b._core, b._video_result = saved
