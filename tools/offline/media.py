"""清晰度、分段、字幕和片段。"""
import json
import os
import re
import subprocess
import sys
import tempfile
import types
import unittest
from testkit import PROGRAMS, needs, needs_program, BRIDGE
from app import core, fastdl
from .support import core_settings
from . import _TMP


class IwaraQualityTest(unittest.TestCase):
    """Source 与 preview 都没写分辨率，顺序和大小都不能决定哪条是原画。"""

    def setUp(self):
        from unittest import mock
        self.enterContext(mock.patch.object(sys, 'path', [BRIDGE, *sys.path]))
        import android_bridge as b
        self.b = b
        self.enterContext(mock.patch.multiple(b, _core=core, _codec_pref='compat', _show_hdr=True, _history=mock.Mock(lookup=lambda _: [])))

    @staticmethod
    def info(*ids):
        levels = ['preview', '360', '540', 'Source']
        return dict(id='test', title='t', extractor_key='Iwara', formats=[
            dict(format_id=fid, height=int(fid) if fid.isdigit() else None, quality=levels.index(fid),
                 ext='mp4', url=f'https://media.example.invalid/{fid}.mp4') for fid in ids or levels])

    def both(self, info):
        return core.build_options(info), self.b._phone_options(info)[1]

    def test_order(self):
        from itertools import permutations
        # 覆盖两组实测顺序 360、540、Source、preview 和 Source、540、360、preview。
        want = [('Source', '原画', 0), ('540', '540p', 540), ('360', '360p', 360), ('preview', '预览', 0)]
        failures = []
        for order in permutations(['preview', '360', '540', 'Source']):
            info = self.info(*order)
            for platform, opts in zip(('pc', 'phone'), self.both(info)):
                videos = [(o.format, o.tag, o.res) for o in opts if o.kind == 'video']
                summary = core.short_summary(info, opts)
                if videos != want or summary != '最高 原画':
                    failures.append((platform, order, videos, summary))
        self.assertFalse(failures, f'{len(failures)}/48 选项或摘要有误：{failures[:1]}')

    def test_without_source(self):
        for info in (self.info('preview', '540', '360'), self.info('360', '540', 'preview')):
            for height in (None, 540):
                next(f for f in info['formats'] if f['format_id'] == 'preview').update(height=height, tbr=9999)
                for opts in self.both(info):
                    self.assertEqual([o.format for o in opts if o.kind == 'video'], ['540', '360', 'preview'])
                    self.assertEqual(core.short_summary(info, opts), '最高 540p')

    def test_webm_and_audio(self):
        from unittest.mock import patch
        self.enterContext(patch.object(self.b, '_media_caps', types.SimpleNamespace(container_for=lambda *args: 'webm')))
        for fid in ('Source', '540', 'preview'):
            info = self.info()
            next(f for f in info['formats'] if f['format_id'] == fid).update(vcodec='vp09', acodec='none', ext='webm')
            info['formats'].append(dict(format_id='opus', vcodec='none', acodec='opus', ext='webm'))
            for opts in self.both(info):
                self.assertEqual([o.streams[0][0] for o in opts if o.kind == 'video'], ['Source', '540', '360', 'preview'])
                self.assertIn(fid + '+opus', [o.format for o in opts])

    def test_source_tied_with_webm(self):
        from unittest.mock import patch
        self.enterContext(patch.object(self.b, '_media_caps', types.SimpleNamespace(container_for=lambda *args: 'webm')))
        for webm in ('Source', '540'):
            for height, want in [(540, ['Source', '540', '360', 'preview']),
                                 (360, ['540', 'Source', '360', 'preview'])]:
                with self.subTest(webm=webm, height=height):
                    info = self.info()
                    info['formats'][-1]['height'] = height
                    next(f for f in info['formats'] if f['format_id'] == webm).update(vcodec='vp09', acodec='none', ext='webm')
                    info['formats'].append(dict(format_id='opus', vcodec='none', acodec='opus', ext='webm'))
                    for opts in self.both(info):
                        self.assertEqual([o.streams[0][0] for o in opts if o.kind == 'video'], want)

    def test_hdr(self):
        info = self.info()
        info['formats'][-1]['dynamic_range'] = 'HDR10'
        for opts in self.both(info):
            self.assertEqual(opts[0].label.split(' · ')[0], '原画 HDR')
        self.b._show_hdr = False
        for opts in (core.build_options(info, hdr=False), self.b._phone_options(info)[1]):
            self.assertEqual([o.format for o in opts if o.kind == 'video'], ['540', '360', 'preview'])

    @needs('PySide6')
    def test_presets(self):
        from app.results_page import ResultsPage
        for info, preset, want in [(self.info(), 'best', 'Source'), (self.info(), 540, '540'), (self.info(), 480, '360'),
                                   (self.info('Source', '540', 'preview'), 360, '540'),
                                   (self.info('Source', 'preview'), 720, 'Source')]:
            opts = core.build_options(info)
            picked = []
            combo = types.SimpleNamespace(count=lambda: len(opts), itemData=opts.__getitem__, setCurrentIndex=picked.append)
            ResultsPage._apply_preset(types.SimpleNamespace(_preset_value=lambda: preset), types.SimpleNamespace(combo=combo))
            self.assertEqual(opts[picked[0]].format, want, preset)

    def test_audio(self):
        info = self.info()
        for i, f in enumerate(info['formats']):
            f.update(filesize=i+1, acodec='aac')
        for opts in self.both(info):
            self.assertEqual({o.format for o in opts if o.kind == 'audio'}, {'360'})

    def test_phone_retry(self):
        info = self.info()
        for f in info['formats']:
            f['format_note'] = f['format_id']
        opts = self.b._phone_options(info)[1]
        by_id = {o.format: o for o in opts if o.kind == 'video'}
        self.assertNotIn(by_id['preview'], self.b._fallback_options(opts, by_id['Source']))
        self.assertFalse(self.b._fallback_options(opts, by_id['preview']))

    def test_requests_and_reopen(self):
        from unittest import mock
        from app.core import direct_media
        from bridge_resume import _signature
        info = self.info()
        other = self.info('Source', '540', '360', 'preview')
        b = self.b
        result = b._video_result(info, 'unused', None, core._Logger(), probe=False)
        self.addCleanup(b.release_result, result['key'])
        desktop = core.build_options(info)
        fresh = b._phone_options(other)[1]
        cb = mock.Mock(is_cancelled=lambda: False)
        for index, fid in enumerate(['Source', '540', '360', 'preview']):
            item = result['options'][index]
            self.assertEqual(item.get('preview', False), fid == 'preview')
            self.assertEqual(direct_media._format(info, desktop[index])['format_id'], fid)
            old = core.QualityOption(fid, fid, fid, 'video', res=int(fid) if fid.isdigit() else 0, streams=[(fid, 0)])
            self.assertEqual(b._choice(old), item['choice'])
            self.assertEqual(_signature(info, old), _signature(other, fresh[index]))
            with tempfile.TemporaryDirectory(dir=_TMP) as dest, mock.patch.object(
                    b, '_download_option', return_value=(['video.mp4'], [])) as request:
                reply = json.loads(b.download(result['key'], item['choice'], dest, cb, want_subs=False))
                self.assertEqual(request.call_args.args[1].streams[0][0], fid)
                self.assertEqual(reply['choice'], item['choice'])

    @needs('yt_dlp')
    def test_old_tasks(self):
        from unittest import mock
        from app import task_store
        from app.history import History, video_key
        b = self.b
        history = History(':memory:')
        self.addCleanup(history.conn.close)
        self.enterContext(mock.patch.object(b, '_history', history))
        url = 'https://media.example.invalid/test'
        info = dict(self.info('360', '540', 'Source', 'preview'), webpage_url=url)
        other = dict(self.info('Source', '540', '360', 'preview'), webpage_url=url)
        history.add_parse('video', video_key(info), 't', '', '', url)
        parsed = self.enterContext(mock.patch.object(core, 'extract', return_value=other))
        cb = mock.Mock(is_cancelled=lambda: False)
        dest = self.enterContext(tempfile.TemporaryDirectory(dir=_TMP))
        work = self.enterContext(tempfile.TemporaryDirectory(dir=_TMP))
        self.enterContext(mock.patch.object(task_store, 'PATH', os.path.join(dest, 'tasks.json')))
        core.yt()
        for fid in ('Source', '540', 'preview'):
            opt = core.QualityOption(fid, fid, fid, 'video', res=540 if fid == '540' else 0, streams=[(fid, 0)])
            video = core.ParsedVideo(url=url, info=info, title='t', platform='Iwara', duration=1, uploader='', options=[opt])
            task = core.DownloadTask(video, opt, dest)
            task.status = core.PAUSED
            saved = task_store._snapshot([task])
            saved[0]['option'].pop('variant', None)
            with open(task_store.PATH, 'w', encoding='utf8') as out:
                json.dump(saved, out)
            restored, = task_store.load()
            params = core.DownloadManager(core_settings, None, None)._build_opts(restored, core._Logger())
            with core.new_ydl(dict(params, quiet=True, check_formats=False)) as ydl:
                selected = ydl.process_video_result(dict(other, formats=[dict(f) for f in other['formats']]), download=False)
            self.assertEqual(selected['format_id'], fid)
            key = b.results.remember((info, [opt]))
            self.addCleanup(b.release_result, key)
            token = b.video_resume_token(key, b._choice(opt))
            parsed.return_value = other
            back = json.loads(b.video_resume(token, work, cb))
            self.assertIn('key', back)
            self.addCleanup(b.release_result, back['key'])
            self.assertEqual(back['choice'], b._choice(opt))
            self.assertFalse(back['restart'])
            parsed.return_value = dict(other, formats=[f for f in other['formats'] if f['format_id'] != fid])
            self.assertIn('error', json.loads(b.video_resume(token, work, cb)))

    def test_official_tiers_and_hdr(self):
        def video(fid, q, title, dr):
            return dict(format_id=fid, quality=q, format=title, ext='mp4', height=1080, vcodec='avc1', dynamic_range=dr)
        info = dict(extractor_key='BiliBili', formats=[video('Source', 80, '1080P', 'SDR'),
                    video('hd', 112, '1080P 高码率', 'SDR'), video('hdr', 125, 'HDR 真彩', 'HDR10')])
        for opts in self.both(info):
            self.assertEqual([o.format for o in opts if o.kind == 'video'], ['hdr', 'hd', 'Source'])
            self.assertEqual(opts[2].tag, '1080P')
        self.b._show_hdr = False
        for opts in (core.build_options(info, hdr=False), self.b._phone_options(info)[1]):
            self.assertEqual([o.format for o in opts if o.kind == 'video'], ['hd', 'Source'])


class CodecPreferenceTest(unittest.TestCase):
    """同一清晰度有几种编码时选哪个：兼容 / 体积 / 画质 / 指定编码，电脑版和手机版一致（2-8）"""

    @staticmethod
    def info():
        def v(fid, codec, h, tbr, proto='https'):
            return {'format_id': fid, 'url': 'https://x/' + fid, 'ext': 'mp4', 'vcodec': codec, 'acodec': 'none',
                    'width': h * 16 // 9, 'height': h, 'tbr': tbr, 'protocol': proto}

        def a(fid, codec, ext, abr):
            return {'format_id': fid, 'url': 'https://x/' + fid, 'ext': ext, 'vcodec': 'none', 'acodec': codec, 'abr': abr,
                    'protocol': 'https'}
        return {'id': '1', 'duration': 100, 'formats': [
            a('m4a', 'mp4a.40.2', 'm4a', 129), a('opus', 'opus', 'webm', 140),
            v('h720', 'avc1.64', 720, 2000), v('v720', 'vp09.00', 720, 1500),
            v('h1080', 'avc1.64', 1080, 4000), v('v1080', 'vp09.00', 1080, 2500), v('a1080', 'av01.0', 1080, 1800),
            v('hls1080', 'avc1.64', 1080, 4300, 'm3u8_native'),          # 和 h1080 是同一个版本，列表里写的码率高一点
            v('premium', 'vp09.00', 1080, 6000, 'm3u8_native'),          # YouTube 的「1080p 高码率版」只有 HLS
            v('v2160', 'vp09.00', 2160, 18000), v('a2160', 'av01.0', 2160, 12000)]}

    def picks(self, options):
        return [o.streams[0][0] for o in options if o.kind == 'video']

    def test_desktop(self):
        info = self.info()
        for pref, want in {'compat': ['v2160', 'h1080', 'h720'],
                           'quality': ['a2160', 'a1080', 'v720'],
                           'best': ['v2160', 'premium', 'h720'],
                           'h264': ['v2160', 'h1080', 'h720'],           # 4K 没有 H.264：按兼容优先选
                           'h265': ['v2160', 'h1080', 'h720'],           # 这个视频没有 H.265
                           'av1': ['a2160', 'a1080', 'h720'],
                           'vp9': ['v2160', 'v1080', 'v720']}.items():
            self.assertEqual(self.picks(core.build_options(info, pref)), want, pref)
        # 没有高码率版时，画质优先不会为了虚高一点的码率去选 HLS
        info['formats'] = [f for f in info['formats'] if f['format_id'] != 'premium']
        self.assertEqual(self.picks(core.build_options(info, 'best')), ['v2160', 'h1080', 'h720'])
        # 有的格式不知道码率：没法比，直链优先
        next(f for f in info['formats'] if f['format_id'] == 'h1080')['tbr'] = None
        self.assertEqual(self.picks(core.build_options(info, 'best'))[1], 'v1080')

    def test_every_setting_is_known(self):
        from app.config import CODEC_PREFERENCES
        self.assertEqual(set(CODEC_PREFERENCES), set(core.CODEC_PREFS))

    def test_phone(self):
        sys.path.insert(0, BRIDGE)
        import android_bridge as b

        class Caps:                             # 安卓 14 以上的手机：AV1 能装进 MP4，VP9 只能存成 WebM
            @staticmethod
            def container_for(codec, w, h, fps, hdr):
                return {'av1': 'mp4', 'vp9': 'webm'}[codec]

        saved = (b._core, b._media_caps, b._codec_pref)
        b._core, b._media_caps = core, Caps
        try:
            for pref, want in {'compat': ['a2160', 'v2160', 'h1080', 'h720'],
                               'quality': ['a2160', 'v2160', 'a1080', 'v720', 'h720'],
                               'best': ['v2160', 'a2160', 'premium', 'h1080', 'h720'],
                               'av1': ['a2160', 'v2160', 'a1080', 'h720'],
                               'vp9': ['v2160', 'a2160', 'v1080', 'h1080', 'v720', 'h720'],
                               '不认识的': ['a2160', 'v2160', 'h1080', 'h720']}.items():
                b.set_codec_pref(pref)
                options = b._phone_options(self.info())[1]
                self.assertEqual(self.picks(options), want, pref)
                for o in options:                   # VP9 配 Opus 存成 WebM，其余配 AAC
                    if o.kind == 'video':
                        self.assertEqual(o.streams[1][0], 'opus' if 'VP9' in o.label else 'm4a', o.label)
        finally:
            b._core, b._media_caps, b._codec_pref = saved


class SeparateHlsAudioTest(unittest.TestCase):
    """HLS 把声音单独放、又没写编码：要和画面合并，不能下出没有声音的视频"""

    INFO = {'id': '1', 'title': 't', 'duration': 60, 'extractor_key': 'Generic', 'formats': [
        {'format_id': 'aud1', 'url': 'a1', 'ext': 'mp4', 'protocol': 'm3u8_native', 'vcodec': 'none', 'acodec': None, 'language': 'en'},
        {'format_id': 'aud2', 'url': 'a2', 'ext': 'mp4', 'protocol': 'm3u8_native', 'vcodec': 'none', 'acodec': None, 'language': 'en'},
        {'format_id': 'v720', 'url': 'v', 'ext': 'mp4', 'protocol': 'm3u8_native', 'vcodec': 'avc1.64001f', 'acodec': 'none', 'width': 1280, 'height': 720, 'tbr': 2000},
    ]}

    def test_merge(self):
        o = core.build_options(self.INFO)
        self.assertEqual(o[0].format, 'v720+aud2')
        self.assertNotIn('无音轨', o[0].label)
        self.assertEqual([x.label for x in o[1:]], ['仅音频 · 原始音轨 · MP4 · 约 938 KB', '仅音频 · 转为 MP3'])
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        saved, b._core = b._core, core
        try:
            self.assertEqual([len(x.streams) for x in b._phone_options(self.INFO)[1]], [2, 1])
        finally:
            b._core = saved

    def test_later_is_better_without_rate(self):
        """YouTube 的 233（低）、234（高）都没写码率：选后面的"""
        fs = [dict(f) for f in self.INFO['formats']]
        fs[0]['format_id'], fs[1]['format_id'] = '233', '234'
        self.assertEqual(core.build_options({**self.INFO, 'formats': fs})[0].format, 'v720+234')
        # 有写明编码和码率的 AAC 时还是选它
        fs.insert(2, {'format_id': '140', 'url': 'a', 'ext': 'm4a', 'vcodec': 'none', 'acodec': 'mp4a.40.2', 'abr': 129, 'language': 'en'})
        self.assertEqual(core.build_options({**self.INFO, 'formats': fs})[0].format, 'v720+140')

    @needs('yt_dlp')
    def test_codec_from_master(self):
        """苹果的例子：aud1 是 AAC、aud2 是 AC-3、aud3 是 E-AC-3，yt-dlp 都没写编码"""
        master = '\n'.join(['#EXTM3U', *(f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud{i}",NAME="English",DEFAULT=YES,URI="a{i}/prog.m3u8"' for i in (1, 2, 3)),
                            '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="sub1",NAME="English",URI="s1/prog.m3u8"',
                            '#EXT-X-STREAM-INF:BANDWIDTH=2,CODECS="avc1.640020,mp4a.40.2",RESOLUTION=960x540,AUDIO="aud1",SUBTITLES="sub1"', 'v5/prog.m3u8',
                            '#EXT-X-STREAM-INF:BANDWIDTH=2,CODECS="avc1.640020,ac-3",RESOLUTION=960x540,AUDIO="aud2"', 'v5/prog.m3u8',
                            '#EXT-X-STREAM-INF:BANDWIDTH=2,CODECS="avc1.640020,ec-3",RESOLUTION=960x540,AUDIO="aud3"', 'v5/prog.m3u8'])
        asked = []

        class Ydl:
            def urlopen(self, req):
                asked.append(req.url)
                return types.SimpleNamespace(url='https://cdn.x/m/master.m3u8', read=lambda: master.encode())       # 跳转过：按跳转后的地址拼

            def write_debug(self, msg):
                raise AssertionError(msg)

        def info():
            return {'formats': [*({'format_id': f'aud{i}', 'vcodec': 'none', 'acodec': None, 'ext': 'mp4', 'protocol': 'm3u8_native',
                                   'url': f'https://cdn.x/m/a{i}/prog.m3u8', 'manifest_url': 'https://x/master.m3u8'} for i in (1, 3, 2)),
                                {'format_id': 'v', 'vcodec': 'avc1', 'acodec': 'none', 'ext': 'mp4', 'protocol': 'm3u8_native', 'height': 540, 'width': 960,
                                 'url': 'https://cdn.x/m/v5/prog.m3u8'}], 'duration': 10}
        got = core.name_hls_audio(Ydl(), info())
        self.assertEqual({f['format_id']: f['acodec'] for f in got['formats'][:3]}, {'aud1': 'mp4a.40.2', 'aud2': 'ac-3', 'aud3': 'ec-3'})
        self.assertEqual((core.build_options(got)[0].format, asked), ('v+aud1', ['https://x/master.m3u8']))
        known = info()
        known['formats'].append({'format_id': '140', 'vcodec': 'none', 'acodec': 'mp4a.40.2', 'ext': 'm4a', 'url': 'u'})
        core.name_hls_audio(Ydl(), known)
        core.name_hls_audio(Ydl(), {'formats': [{'format_id': 'h', 'vcodec': 'avc1', 'acodec': 'mp4a', 'ext': 'mp4', 'url': 'u'}]})
        core.name_hls_audio(Ydl(), {'_type': 'playlist', 'entries': []})
        self.assertEqual(len(asked), 1)                 # 有写明编码的声音、或者没有单独的声音：不多读

    def test_strip_id3(self):
        from app import fragfix
        tag = b'ID3\x03\x00\x00\x00\x00\x00\x0fPRIV\x00\x00\x00\x05\x00\x00owner'
        self.assertEqual(len(tag), 25)
        aac = [b'\xff\xf1' + bytes([i]) * 500 + b'ID3 not a tag' + b'x' * 30 for i in range(3)]
        path = os.path.join(_TMP, 'packed.aac')
        with open(path, 'wb') as f:
            f.write(b''.join(tag + a for a in aac) + tag)
        self.assertEqual(fragfix.strip_id3(path), 4)
        with open(path, 'rb') as f:
            self.assertEqual(f.read(), b''.join(aac))
        self.assertEqual(fragfix.strip_id3(path), 0)            # 没有标签的不动
        self.assertFalse(os.path.exists(path + '.noid3'))
        with open(path, 'wb') as f:
            f.write(tag + b'not audio')                         # 后面不是声音：不动
        self.assertEqual(fragfix.strip_id3(path), 0)

    def test_storyboards_are_not_audio(self):
        self.assertFalse(core._is_audio({'vcodec': 'none', 'acodec': 'none', 'ext': 'mhtml'}))
        self.assertFalse(core._is_audio({'vcodec': 'none', 'ext': 'jpg'}))
        self.assertTrue(core._is_audio({'vcodec': 'none', 'acodec': 'opus', 'ext': 'webm'}))


class HlsSubsTest(unittest.TestCase):
    """片头和正片拼在一起的 HLS 字幕（TED）：时间要加上片头的长度，第一句不能和占位的空字幕粘在一起"""

    LIST = '\n'.join(['#EXTM3U', '#EXT-X-VERSION:4', '#EXT-X-PLAYLIST-TYPE:VOD', '#EXTINF:3.5040,', 'en.vtt?segment=-2', '#EXT-X-DISCONTINUITY',
                      '#EXTINF:30.0,', 'en.vtt?segment=0', '#EXTINF:30.0,', 'en.vtt?segment=1', '#EXT-X-ENDLIST'])
    SEGS = {'en.vtt?segment=-2': 'WEBVTT\n\n00:00:00.000 --> 00:00:00.001\n\xa0',
            'en.vtt?segment=0': 'WEBVTT\n\n00:00:02.103 --> 00:00:04.678\nGood <c.x>morning</c>.\nHow &amp; <i>are</i> you?\n\n'
                                '00:29.000 --> 00:31.500 align:start\nacross',
            'en.vtt?segment=1': 'WEBVTT\r\n\r\n00:29.000 --> 00:31.500 align:start\r\nacross\r\n\r\n00:00:40.000 --> 00:00:41.000\r\nend\r\n'}

    def test_join(self):
        text = core._hls_srt(self.LIST, self.SEGS.__getitem__, True)
        self.assertEqual(text, '1\n00:00:05,607 --> 00:00:08,182\nGood morning.\nHow & <i>are</i> you?\n\n'
                               '2\n00:00:32,504 --> 00:00:35,004\nacross\n\n3\n00:00:43,504 --> 00:00:44,504\nend\n\n')
        self.assertIn('1\n00:00:02,103 --> 00:00:04,678\n', core._hls_srt(self.LIST, self.SEGS.__getitem__, False))       # 直链没有片头

    def test_left_alone(self):
        self.assertIsNone(core._hls_srt(self.LIST.replace('#EXT-X-DISCONTINUITY\n', ''), self.SEGS.__getitem__, True))
        stamped = {k: v.replace('WEBVTT', 'WEBVTT\nX-TIMESTAMP-MAP=MPEGTS:900000,LOCAL:00:00:00.000') for k, v in self.SEGS.items()}
        self.assertIsNone(core._hls_srt(self.LIST, stamped.__getitem__, True))          # 自己写了时间对照的：yt-dlp 能处理

    @needs('yt_dlp')
    def test_replace_in_info(self):
        info = {'formats': [{'format_id': 'v', 'protocol': 'm3u8_native'}, {'format_id': 'd', 'protocol': 'https'}],
                'subtitles': {'en': [{'ext': 'vtt', 'protocol': 'm3u8_native', 'url': 'https://x/a/en.m3u8?z=1'}],
                              'fr': [{'ext': 'vtt', 'url': 'https://x/fr.vtt'}]}}
        asked = []

        class Ydl:
            def urlopen(self, req):
                asked.append(req.url)
                body = HlsSubsTest.LIST if 'm3u8' in req.url else HlsSubsTest.SEGS[req.url.rsplit('/', 1)[1]]
                return types.SimpleNamespace(read=lambda: body.encode())

            def write_debug(self, msg):
                raise AssertionError(msg)

        def opt(fid):
            return core.QualityOption('', '', fid, 'video', streams=[(fid, 0)])
        new = core.fix_hls_subs(Ydl(), info, ['en', 'fr', 'de'], opt('v'))
        self.assertIn('00:00:05,607', new['subtitles']['en'][0]['data'])
        self.assertEqual((new['subtitles']['en'][0]['ext'], new['subtitles']['fr']), ('srt', info['subtitles']['fr']))
        self.assertIn('https://x/a/en.vtt?segment=0', asked)
        self.assertIn('00:00:02,103', core.fix_hls_subs(Ydl(), info, ['en'], opt('d'))['subtitles']['en'][0]['data'])
        self.assertIs(core.fix_hls_subs(Ydl(), info, ['fr'], opt('v')), info)


class ClipTest(unittest.TestCase):
    """安卓「只下一段」（2-2）：裁分片列表、按需读取"""

    M3U8 = '\n'.join(['#EXTM3U', '#EXT-X-VERSION:6', '#EXT-X-TARGETDURATION:6', '#EXT-X-MEDIA-SEQUENCE:10', '#EXT-X-PLAYLIST-TYPE:VOD',
                      '#EXT-X-INDEPENDENT-SEGMENTS', '#EXT-X-KEY:METHOD=AES-128,URI="k1"', '#EXT-X-MAP:URI="init.mp4"',
                      *(x for i in range(10) for x in (
                          *(['#EXT-X-KEY:METHOD=AES-128,URI="k2"'] if i == 5 else []),
                          *(['#EXT-X-DISCONTINUITY'] if i == 6 else []), '#EXTINF:6.0,', f'seg{i}.m4s')), '#EXT-X-ENDLIST'])

    def test_m3u8(self):
        from app import clip
        text, offset = clip.trim_m3u8(self.M3U8, 31, 41)            # 第 5、6 片（30～42 秒）
        self.assertEqual(offset, 30.0)
        self.assertEqual([x for x in text.splitlines() if not x.startswith('#')], ['seg5.m4s', 'seg6.m4s'])
        self.assertIn('#EXT-X-MEDIA-SEQUENCE:15', text)             # 没写 IV 的加密分片用序号当 IV，不能变
        self.assertIn('k2', text)
        self.assertNotIn('k1', text)
        self.assertIn('init.mp4', text)
        self.assertLess(text.index('init.mp4'), text.index('seg5'))
        self.assertLess(text.index('DISCONTINUITY'), text.index('seg6'))
        self.assertTrue(text.startswith('#EXTM3U\n'))
        self.assertTrue(text.endswith('#EXT-X-ENDLIST\n'))
        text, offset = clip.trim_m3u8(self.M3U8, 0, 1000)
        self.assertEqual((offset, text.count('.m4s')), (0.0, 10))
        text, offset = clip.trim_m3u8(self.M3U8.replace('#EXT-X-INDEPENDENT-SEGMENTS', '#EXT-X-FOO'), 31, 41)
        self.assertEqual((offset, text.count('.m4s')), (24.0, 3))   # 没说每片都能单独解码：往前多留一片
        self.assertIsNone(clip.trim_m3u8(self.M3U8, 60, 70))        # 超出视频长度
        self.assertIsNone(clip.trim_m3u8(self.M3U8.replace('#EXT-X-ENDLIST', ''), 5, 9))         # 直播中
        self.assertIsNone(clip.trim_m3u8('#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nv.m3u8\n#EXT-X-ENDLIST', 5, 9))

    def test_byterange(self):
        from app import clip
        src = '\n'.join(['#EXTM3U', '#EXT-X-INDEPENDENT-SEGMENTS', '#EXTINF:4,', '#EXT-X-BYTERANGE:100@50', 'a.ts', '#EXTINF:4,',
                         '#EXT-X-BYTERANGE:200', 'a.ts', '#EXTINF:4,', '#EXT-X-BYTERANGE:300', 'a.ts', '#EXT-X-ENDLIST'])
        text, offset = clip.trim_m3u8(src, 8.5, 9)
        self.assertEqual(offset, 8.0)
        self.assertIn('#EXT-X-BYTERANGE:300@350', text)             # 没写起点的接着上一片：裁掉前面的以后要写明白
        self.assertEqual(text.count('a.ts'), 1)

    def test_dash(self):
        from app import clip
        frags = [{'url': 'init'}] + [{'url': f's{i}', 'duration': 5.0} for i in range(6)]
        kept, offset = clip.trim_fragments(frags, 12, 16)
        self.assertEqual(([f['url'] for f in kept], offset), (['init', 's2', 's3'], 10.0))
        self.assertIsNone(clip.trim_fragments([{'url': 'a'}, {'url': 'b'}], 1, 2))
        self.assertIsNone(clip.trim_fragments(None, 1, 2))

    @needs_program('ffmpeg')
    def test_mp4_start(self):
        from app import clip
        ff = PROGRAMS['ffmpeg']
        d = tempfile.mkdtemp(dir=_TMP)
        subprocess.run([ff, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=size=160x120:rate=25:duration=12', '-g', '25', '-pix_fmt', 'yuv420p',
                        '-f', 'hls', '-hls_time', '3', '-hls_list_size', '0', '-hls_segment_type', 'fmp4', 'v.m3u8'], check=True, cwd=d)
        with open(os.path.join(d, 'v.m3u8'), encoding='utf-8') as f:
            text, offset = clip.trim_m3u8(f.read(), 7, 8)
        self.assertEqual(text.count('.m4s'), 2)                     # 没有 INDEPENDENT-SEGMENTS：多留前一片
        joined = os.path.join(d, 'cut.mp4')
        with open(joined, 'wb') as out:
            for name in ['init.mp4'] + [x for x in text.splitlines() if x.endswith('.m4s')]:
                with open(os.path.join(d, name), 'rb') as f:
                    out.write(f.read())
        self.assertAlmostEqual(clip.mp4_start(joined), offset, places=2)
        self.assertEqual(offset, 3.0)
        self.assertIsNone(clip.mp4_start(os.path.join(d, 'v.m3u8')))

    def test_range_reader(self):
        from app import clip
        data = bytes(range(256)) * 40
        asked = []

        class Resp:
            def __init__(self, status, body, headers):
                self.status, self.body, self.headers = status, body, headers

            def read(self, n):
                out, self.body = self.body[:n], self.body[n:]
                return out

            def close(self):
                pass

        def urlopen(url, headers):
            asked.append(url)
            self.assertNotEqual(headers['Range'], 'x')
            if url == 'bad':
                raise OSError('断开了')
            if url == 'whole':
                return Resp(200, data, {})
            a, b = re.match(r'bytes=(\d+)-(\d+)', headers['Range']).groups()
            a, b = int(a), min(int(b), len(data) - 1)
            return Resp(206, data[a:b + 1], {'Content-Range': f'bytes {a}-{b}/{len(data)}'})

        r = clip.RangeReader(['bad', 'good'], {'Range': 'x', 'User-Agent': 'u'}, urlopen)
        self.assertEqual(r.open(), len(data))
        self.assertEqual(asked, ['bad', 'good'])                    # 一个地址连不上换下一个
        self.assertEqual(r.read(1000, 3000), data[1000:3000])
        self.assertEqual(r.read(len(data) - 10, len(data) + 500), data[-10:])       # 最后一块不满
        with self.assertRaises(fastdl.RangeUnsupported):
            clip.RangeReader(['whole'], {}, urlopen).open()

    def reader(self, answers, **kw):
        """answers：每次请求依次怎么回（'ok'、状态码、异常）；返回 (reader, 请求过的地址, 重试时说的话)"""
        from app import clip
        asked, said = [], []

        class Resp:
            def __init__(self, a, b):
                self.status, self.body = 206, b'x' * (b - a + 1)
                self.headers = {'Content-Range': f'bytes {a}-{b}/5000'}

            def read(self, n):
                out, self.body = self.body[:n], self.body[n:]
                return out

            def close(self):
                pass

        def urlopen(url, headers):
            asked.append(url)
            a = answers.pop(0) if answers else 'ok'
            if a == 'ok':
                return Resp(*(int(x) for x in re.match(r'bytes=(\d+)-(\d+)', headers['Range']).groups()))
            if isinstance(a, int):
                e = OSError(f'HTTP Error {a}')
                e.status = a
                raise e
            raise a

        r = clip.RangeReader(kw.pop('urls', ['u1']), {}, urlopen, on_retry=lambda e, n, total: said.append((str(e), n, total)), **kw)
        r._wait = lambda sec: r._check()                            # 测试不真的等
        return r, asked, said

    def test_range_reader_retries(self):
        r, asked, said = self.reader([OSError('断开')] * 9)
        self.assertEqual(len(r.read(0, 100)), 100)                  # 断网一阵子：第 10 次连上了
        self.assertEqual((len(asked), said[0], said[-1]), (10, ('断开', 2, 10), ('断开', 10, 10)))
        self.assertIsNone(r.error)
        r, asked, said = self.reader([OSError('断开')] * 20)
        with self.assertRaises(OSError):
            r.read(0, 100)
        self.assertEqual((len(asked), str(r.error)), (10, '断开'))
        r, asked, said = self.reader([500] * 20)                    # 一开始服务器就报错：不用试那么多次
        with self.assertRaises(OSError):
            r.open()
        self.assertEqual(len(asked), 3)

    def test_range_reader_expired(self):
        new = []

        def renew():
            new.append(1)
            return ['v1']
        r, asked, said = self.reader([403, 403], urls=['u1', 'u2'], renew=renew)
        self.assertEqual(len(r.read(0, 100)), 100)
        self.assertEqual((asked, new, r.urls), (['u1', 'u2', 'v1'], [1], ['v1']))       # 两个地址都被拒绝了才重新解析
        self.assertEqual(len(r.read(100, 200)), 100)
        self.assertEqual(asked[-1], 'v1')
        r, asked, said = self.reader([403] * 9, renew=renew)
        with self.assertRaises(OSError):
            r.read(0, 100)
        self.assertEqual((asked, len(new)), (['u1', 'v1'], 2))      # 新地址也不行：不再折腾
        r, asked, said = self.reader([404])
        with self.assertRaises(OSError):
            r.read(0, 100)
        self.assertEqual(asked, ['u1'])

    def test_range_reader_stops(self):
        r, asked, said = self.reader([OSError('断开')] * 20)
        r.on_retry = lambda *a: setattr(r, 'closed', True)
        with self.assertRaises(fastdl.Cancelled):
            r.read(0, 100)
        self.assertEqual((len(asked), r.error), (1, None))
        r, asked, said = self.reader([], is_cancelled=lambda: True)
        with self.assertRaises(fastdl.Cancelled):
            r.read(0, 100)
        self.assertEqual(asked, [])

    def test_label(self):
        from app import clip
        self.assertEqual(clip.label((83, 125.7)), '1m23s-2m05s')
        self.assertEqual(clip.label((0, 3723)), '0m00s-1h02m03s')


class SubtitlePickTest(unittest.TestCase):
    """选哪几种字幕、没写大小的声音怎么算（TED 上发现的）"""

    @staticmethod
    def info(*langs, **kw):
        return {'subtitles': {x: [{'url': 'u', 'ext': 'srt'}] for x in langs}, **kw}

    def test_case(self):
        """TED 的语言代码全是小写"""
        self.assertEqual(core.pick_subtitles(self.info('pt-br', 'en', 'zh-cn', 'zh-tw', language='en')), (['zh-cn', 'en'], []))
        self.assertEqual(core.pick_subtitles(self.info('en', 'zh_TW', language='en')), (['zh_TW', 'en'], []))
        self.assertEqual(core.pick_subtitles(self.info('zh-Hant', 'zh-Hans', 'ja', language='ja')), (['zh-Hans', 'ja'], []))
        self.assertEqual(core.pick_subtitles(self.info('en', 'zh-cn', language='en'), 'zh'), (['zh-cn'], []))
        self.assertEqual([core.sub_name(x) for x in ('zh-cn', 'zh_TW', 'zh-Hans', 'en-US', 'pt-br', 'en-orig', 'mfe')],
                         ['简中', '繁中', '简中', '英文', '葡文', '英文', 'mfe'])

    def test_original_language(self):
        """选中的格式没写语言时，从声音那条格式上看；好几种配音、没说哪个是原声时不猜"""
        audio = {'format_id': 'a', 'vcodec': 'none', 'acodec': 'mp4a'}
        got = core.pick_subtitles(self.info('pt-br', 'en', 'zh-cn', formats=[{**audio, 'language': 'en'}, {'format_id': 'v', 'vcodec': 'avc1'}]))
        self.assertEqual(got, (['zh-cn', 'en'], []))
        dubbed = [{**audio, 'language': 'fr', 'language_preference': -1}, {**audio, 'language': 'en-US', 'language_preference': 10}]
        self.assertEqual(core.pick_subtitles(self.info('fr', 'en', formats=dubbed)), (['en'], []))
        self.assertEqual(core._orig_lang({'formats': [{**audio, 'language': 'fr'}, {**audio, 'language': 'en'}]}), '')
        # 既有 pt 又有 pt-br：先要完全一样的
        self.assertEqual(core.pick_subtitles(self.info('pt-br', 'pt', language='pt'), 'zh_orig'), (['pt'], []))

    def test_all(self):
        """「全部」最多 20 种：中文、原语言、英文一定在里面"""
        langs = [f'x{i}' for i in range(30)] + ['en', 'ja', 'zh-cn']
        got = core.pick_subtitles(self.info(*langs, language='ja'), 'all')[0]
        self.assertEqual((got[:4], len(got)), (['zh-cn', 'ja', 'en', 'x0'], 20))
        self.assertEqual(core.pick_subtitles(self.info('en', 'fr'), 'all'), (['en', 'fr'], []))
        self.assertEqual(core.pick_subtitles(self.info('danmaku', 'live_chat'), 'all'), ([], []))

    def test_audio_size(self):
        """HLS 里单独放的声音不写码率：按 128 kbps 估，选项里的大小才和存下来的差不多"""
        hls = {'ext': 'mp4', 'protocol': 'm3u8_native', 'url': 'u'}
        info = {'duration': 1000, 'formats': [{**hls, 'format_id': 'a', 'vcodec': 'none', 'acodec': 'mp4a.40.2'},
                                              {**hls, 'format_id': 'd', 'vcodec': 'none', 'acodec': 'ec-3'},
                                              {**hls, 'format_id': 'v', 'vcodec': 'avc1', 'acodec': 'none', 'height': 360, 'width': 640, 'tbr': 800}]}
        best = core.build_options(info)[0]
        self.assertEqual((best.streams, best.size), ([('v', 100_000_000), ('a', 16_000_000)], 116_000_000))
        self.assertEqual(core._size(info['formats'][1], 1000), 0)       # 杜比的码率差很多：不猜
        self.assertEqual(core._size({'format_id': 'v', 'vcodec': 'avc1', 'height': 360}, 1000), 0)


@needs_program('ffmpeg')
class EmbedSubsTest(unittest.TestCase):
    """把字幕嵌入视频（2-4）：视频、声音、封面都不动，字幕按语言排好、第一条默认显示，放好后删掉单独的字幕文件"""

    FF = os.path.dirname(PROGRAMS['ffmpeg'])

    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=_TMP)
        self.logs = []

    def ff(self, *args):
        subprocess.run([os.path.join(self.FF, 'ffmpeg.exe'), '-v', 'error', '-y', *args], check=True, cwd=self.dir)

    def make(self, name='片 [1080p].mp4', codec=('libx264', 'aac')):
        """和真下载的一样：先有视频，再把封面放进去（封面只有 MP4 有）"""
        self.ff('-f', 'lavfi', '-i', 'testsrc=size=160x120:rate=10:duration=2', '-f', 'lavfi', '-i', 'sine=duration=2',
                '-pix_fmt', 'yuv420p', '-c:v', codec[0], '-c:a', codec[1], name)
        if name.endswith('.mp4'):
            self.ff('-f', 'lavfi', '-i', 'color=red:size=64x64', '-frames:v', '1', 'cover.jpg')
            self.ff('-i', name, '-i', 'cover.jpg', '-map', '0', '-map', '1', '-c', 'copy', '-disposition:v:1', 'attached_pic', 'tmp.mp4')
            os.replace(os.path.join(self.dir, 'tmp.mp4'), os.path.join(self.dir, name))
            os.remove(os.path.join(self.dir, 'cover.jpg'))
        path = os.path.join(self.dir, name)
        self.assertEqual([x['codec_type'] for x in self.streams(path)][:2], ['video', 'audio'])      # 素材本身要有画面和声音
        return path

    def sub(self, video, lang, text):
        path = f'{os.path.splitext(video)[0]}.{lang}.srt'
        with open(path, 'w', encoding='utf-8') as f:
            f.write(f'1\n00:00:00,500 --> 00:00:01,500\n{text}\n')
        return path

    def streams(self, path):
        out = subprocess.run([os.path.join(self.FF, 'ffprobe.exe'), '-v', 'error', '-show_streams', '-of', 'json', path],
                             capture_output=True, check=True).stdout
        return json.loads(out)['streams']

    def subs(self, path):
        return [x for x in self.streams(path) if x['codec_type'] == 'subtitle']

    def md5(self, path):
        return subprocess.run([os.path.join(self.FF, 'ffmpeg.exe'), '-v', 'error', '-i', path, '-map', '0:v:0', '-map', '0:a', '-c', 'copy',
                               '-f', 'streamhash', '-hash', 'md5', '-'], capture_output=True, check=True).stdout

    def embed(self, video, langs, autos=(), burned=''):
        from app.config import Settings
        m = core.DownloadManager(Settings, lambda t: None, lambda lv, msg: self.logs.append((lv, msg)))
        v = core.ParsedVideo(url='u', info={'id': '1'}, title='片', platform='X', duration=2, uploader='', options=[])
        t = core.DownloadTask(v, core.QualityOption('1080p', '1080p', 'x', 'video', streams=[('x', 0)]), self.dir)
        t.filepath, t.burned_path = video, burned
        m._embed_subs(t, list(langs), list(autos))
        return t

    def test_mp4(self):
        video = self.make()
        subs = [self.sub(video, 'zh-Hans', '你好'), self.sub(video, 'en', 'hello')]
        before = self.md5(video)
        t = self.embed(video, ['zh-Hans', 'en'], autos=['en'])
        self.assertTrue(t.subs_embedded, self.logs)
        self.assertEqual(self.md5(video), before)                       # 画面、声音一个字节都没变
        s = self.streams(video)                                         # 封面在 MP4 里不是一条轨道，ffprobe 总把它列在最后
        self.assertEqual([(x['codec_type'], x['codec_name']) for x in s],
                         [('video', 'h264'), ('audio', 'aac'), ('subtitle', 'mov_text'), ('subtitle', 'mov_text'), ('video', 'mjpeg')])
        self.assertEqual(s[4]['disposition']['attached_pic'], 1)        # 封面还在
        subs_in = self.subs(video)
        self.assertEqual([x['tags']['language'] for x in subs_in], ['chi', 'eng'])
        self.assertEqual([x['tags']['handler_name'] for x in subs_in], ['简中', '英文(自动)'])
        self.assertEqual([x['disposition']['default'] for x in subs_in], [1, 0])
        self.assertFalse([p for p in subs if os.path.exists(p)])
        self.assertEqual(os.listdir(self.dir), [os.path.basename(video)])      # 没留下临时文件
        self.sub(video, 'zh-Hans', '再来一次')                             # 重新下载：不会越放越多
        self.embed(video, ['zh-Hans'])
        self.assertEqual(len(self.subs(video)), 1)
        self.ff('-i', video, '-map', '0:s:0', 'out.srt')
        with open(os.path.join(self.dir, 'out.srt'), encoding='utf-8') as f:
            self.assertIn('再来一次', f.read())

    def test_only_burned_kept(self):
        video = self.make('片 [1080p] [弹幕版].mp4')
        self.sub(video, 'zh-CN', '你好')
        t = self.embed(video, ['zh-CN'], burned=video)
        self.assertTrue(t.subs_embedded)
        self.assertEqual([x['codec_name'] for x in self.subs(video)], ['mov_text'])

    def test_original_and_burned(self):
        video, burned = self.make(), self.make('片 [1080p] [弹幕版].mp4')
        self.sub(video, 'zh-CN', '你好')                                  # 两个都留时字幕和原视频同名
        self.embed(video, ['zh-CN'], burned=burned)
        for p in (video, burned):
            self.assertEqual([x['codec_name'] for x in self.subs(p)], ['mov_text'], p)

    def test_webm(self):
        video = self.make('片.webm', ('libvpx', 'libopus'))
        self.sub(video, 'zh-CN', '你好')
        self.embed(video, ['zh-CN'])
        self.assertEqual([x['codec_name'] for x in self.subs(video)], ['webvtt'])

    def test_failure_keeps_files(self):
        video = self.make()
        path = self.sub(video, 'en', 'x')
        with open(path, 'wb') as f:
            f.write(b'\0\1\2 not a subtitle')
        with open(video, 'rb') as f:
            before = f.read()
        t = self.embed(video, ['en'])
        self.assertFalse(t.subs_embedded)
        self.assertTrue(os.path.exists(path))
        with open(video, 'rb') as f:
            self.assertEqual(f.read(), before)
        self.assertEqual(len(os.listdir(self.dir)), 2)
        self.assertEqual(self.logs[-1][0], 'warning')


@needs('PySide6')
class SectionTwiceTest(unittest.TestCase):
    """同一段又点一次「下载片段」：正在下的提醒一声；下载过的先问；快速剪过、这次要精确剪的直接下"""

    def setUp(self):
        import types
        from unittest import mock
        from app import gui, results_page
        self.gui = gui
        opt = core.QualityOption('1080P', '1080P', '1080P', 'video')
        video = core.ParsedVideo(url='https://x.com/v', info={'id': 'v1', 'extractor_key': 'Generic'}, title='测试', platform='网页',
                                 duration=100, uploader='', options=[opt])
        self.recs, self.said, self.asked, self.answer = [], [], [], None
        manager = types.SimpleNamespace(tasks=[])
        manager.add = manager.tasks.append
        self.win = types.SimpleNamespace(
            rows={1: types.SimpleNamespace(state='ok', video=video, combo=None)}, manager=manager, settings=core_settings(), task_row={},
            notify=lambda text, *a: self.said.append(text), cloud_wanted=lambda: False, _history_of=lambda v: self.recs)
        self.win._ask_again = lambda *a: gui.MainWindow._ask_again(self.win, *a)
        self.pick = dict(section=(10.0, 20.0), precise=False)

        class Dialog:
            option = opt
            section = property(lambda d: self.pick['section'])
            precise = property(lambda d: self.pick['precise'])

            def __init__(self, *a):
                pass

            def exec(self):
                return True

        def ask(_win, title, *a, **k):
            self.asked.append(title)
            return self.answer
        for target, new in ((results_page, {'SectionDialog': Dialog}), (gui.ui, {'ask': ask})):
            p = mock.patch.multiple(target, **new)
            p.start()
            self.addCleanup(p.stop)

    def go(self):
        self.gui.MainWindow._download_section(self.win, 1)
        return self.win.manager.tasks

    def test_running(self):
        self.assertEqual(len(self.go()), 1)
        self.assertEqual(len(self.go()), 1)
        self.assertEqual(self.said[-1], '这一段已经在下载列表里了')
        self.pick['precise'] = True
        self.assertEqual(len(self.go()), 2)                    # 精确剪切的是另一个文件

    def test_done(self):
        t = self.go().pop()
        self.recs = [dict(quality=t.tag, filepath='D:/x.mp4', ts=0, exists=True)]
        self.assertEqual(self.go(), [])                        # 点了「取消」
        self.assertEqual(self.asked, ['「1080P · 片段 0m10s-0m20s」已经下载过了'])
        self.answer = 'again'
        self.assertTrue(self.go().pop().overwrite)
        self.pick['precise'] = True
        self.assertFalse(self.go().pop().overwrite)            # 只有快速剪的：精确的没下载过，不问
        self.assertEqual(len(self.asked), 2)


class OriginalAudioTest(unittest.TestCase):
    def variants(self, *tracks):
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        from unittest.mock import patch
        info = dict(formats=[dict(format_id=str(i), ext='mp4', width=640, height=160 + i * 80,
                                  vcodec='none' if x == 'solo' else 'avc1', acodec='aac' if x == 'solo' else x,
                                  filesize=1024 * (i + 1)) for i, x in enumerate(tracks)])
        with patch.object(b, '_core', core):
            return core.build_options(info), b._phone_options(info)[1]

    def test_prefer_voice_and_show_transfer(self):
        for opts in self.variants('none', 'mp4a.40.2', 'aac'):
            audio = next(o for o in opts if o.convert == 'm4a')
            self.assertEqual((audio.size, audio.kind, audio.format), (2048, 'audio', '1'))
            self.assertIn('下载视频', audio.label)
            self.assertIn(core.fmt_size(2048), audio.label)
            self.assertTrue(all(o.format != '0' for o in opts if o.kind == 'audio'))
        for opts in self.variants('aac', 'solo'):
            self.assertFalse(any(o.convert == 'm4a' for o in opts))
            self.assertTrue(any(o.kind == 'audio' and o.format == '1' for o in opts))

    def test_unavailable(self):
        for opts in self.variants('none'):
            self.assertEqual([o.kind for o in opts], ['video'])
            self.assertIn('无音轨', opts[0].label)
        for opts in self.variants('opus'):
            self.assertFalse(any(o.convert == 'm4a' for o in opts))
            self.assertIn('不支持', opts[0].label)
        for opts in self.variants(None):
            self.assertIn('确认', next(o for o in opts if o.convert == 'm4a').label)

    @needs_program('ffmpeg')
    def test_reject_unowned_video(self):
        from pathlib import Path
        folder = Path(tempfile.mkdtemp(dir=_TMP))
        source, target = folder / 'temp.mp4', folder / 'track.m4a'
        opt = core.QualityOption('音频', '音频', 'v', 'audio')
        task = core.DownloadTask(core.ParsedVideo('demo', {}, '样本', '网页', 1, '', [opt]), opt, str(folder))
        task._expected_name = str(target)
        manager = core.DownloadManager(core_settings, lambda t: None, lambda *_: None)
        source.write_bytes(b'old')
        task.files.remember(str(source))
        source.unlink()
        for present in (False, True):
            with self.subTest(present=present):
                if present:
                    subprocess.run([PROGRAMS['ffmpeg'], '-v', 'error', '-f', 'lavfi', '-i', 'color=size=160x120:duration=1',
                                    '-f', 'lavfi', '-i', 'sine=duration=1', '-c:v', 'libx264', '-c:a', 'aac', source],
                                   check=True)
                    before = source.read_bytes()
                with self.assertRaisesRegex(RuntimeError, '临时视频已变化'):
                    manager._extract_audio(task, str(source))
                self.assertFalse(target.exists())
                if present:
                    self.assertEqual(source.read_bytes(), before)

    @needs('yt_dlp')
    @needs_program('ffmpeg')
    def test_save(self):
        from pathlib import Path
        from unittest import mock
        from .support import _Server
        folder = Path(tempfile.mkdtemp(dir=_TMP))
        dest = folder / 'saved'
        dest.mkdir()
        neighbor = dest / '样本 [音频].mp4'
        neighbor.write_bytes(b'picture')
        other = dest / '.vd-neighbor'
        other.mkdir()
        (other / 'source.mp4').write_bytes(b'keep')

        def ff(*args):
            return subprocess.run([PROGRAMS['ffmpeg'], '-v', 'error', '-xerror', *args], cwd=folder,
                                  capture_output=True, check=True).stdout
        ff('-f', 'lavfi', '-i', 'color=size=160x120:rate=10:duration=2', '-c:v', 'libx264', 'silent.mp4')
        for codec, name in [('aac', 'good.mp4'), ('libmp3lame', 'other.mp4')]:
            ff('-i', 'silent.mp4', '-f', 'lavfi', '-i', 'sine=duration=2', '-c:v', 'copy', '-c:a', codec, name)
        (folder / 'bad.mp4').write_bytes(b'damaged' * 128)

        def serve(h, n):
            body = (folder / sample).read_bytes()
            h.send_response(200)
            h.send_header('Content-Type', 'video/mp4')
            h.send_header('Content-Length', str(len(body)))
            h.end_headers()
            h.wfile.write(body)
        srv = _Server(serve)
        self.addCleanup(srv.close)
        url = f'http://127.0.0.1:{srv.port}/file.mp4'

        def run(cancel=False):
            info = dict(id='s', title='样本', webpage_url=url, extractor='generic', extractor_key='Generic',
                        formats=[dict(format_id='v', url=url, ext='mp4', vcodec='avc1')])
            opt = next(o for o in core.build_options(info) if o.convert == 'm4a')
            v = core.ParsedVideo(url, info, '样本', '网页', 2, '', [opt])
            task = core.DownloadTask(v, opt, str(dest))

            def changed(t):
                if cancel and t.stage == '提取音轨':
                    t._stop = 'cancel'
            core.DownloadManager(core_settings, changed, lambda *_: None)._download(task)
            self.assertEqual(neighbor.read_bytes(), b'picture')
            self.assertEqual((other / 'source.mp4').read_bytes(), b'keep')
            self.assertFalse([p for p in dest.iterdir() if p not in (other, neighbor) and p.suffix != '.m4a'])
            return task
        for sample in ('silent.mp4', 'bad.mp4', 'other.mp4'):
            task = run()
            self.assertEqual(task.status, core.FAILED, task.error)
            self.assertFalse(task.outputs)
        sample = 'good.mp4'
        self.assertEqual(run(True).status, core.CANCELED)
        with mock.patch.object(core.DownloadManager, '_publish_audio', side_effect=OSError('写入失败')):
            self.assertEqual(run().status, core.FAILED)
        self.assertFalse(list(dest.glob('*.m4a')))
        from app.history import History
        from app.task_files import output_paths
        history = History(':memory:')
        self.addCleanup(history.conn.close)
        user = dest / '样本 [音频].m4a'
        user.write_bytes(b'mine')
        saved = []
        for _ in range(2):
            task = run()
            self.assertEqual(task.status, core.DONE, task.error)
            out = Path(task.filepath)
            self.assertEqual(out.suffix, '.m4a')
            self.assertEqual([(o['kind'], o['path']) for o in task.outputs], [('audio', str(out))])
            history.add(task)
            self.assertEqual(history.lookup(task.video.info)[0]['filepath'], str(out))
            self.assertEqual([p for p, _ in output_paths(task.outputs, str(neighbor))], [str(out)])
            self.assertNotIn(out, saved)
            saved.append(out)
            raw = subprocess.check_output([os.path.join(os.path.dirname(PROGRAMS['ffmpeg']), 'ffprobe.exe'),
                                           '-v', 'error', '-show_streams', '-of', 'json', out])
            streams = json.loads(raw)['streams']
            self.assertEqual([s['codec_name'] for s in streams], ['aac'])
            self.assertAlmostEqual(float(streams[0]['duration']), 2, delta=.08)
            ff('-i', out, '-f', 'null', '-')
            def packets(path):
                return ff('-i', path, '-map', '0:a:0', '-c', 'copy', '-f', 'hash', '-')
            self.assertEqual(packets(out), packets(sample))
            self.assertEqual(user.read_bytes(), b'mine')
        self.assertEqual(saved[0].read_bytes(), saved[1].read_bytes())
        saved[1].write_bytes(b'new file belonging to someone else')
        self.assertEqual(output_paths(task.outputs, str(neighbor)), [])


@needs('yt_dlp')
@needs_program('ffmpeg')
class SameNameTest(unittest.TestCase):
    def setUp(self):
        from pathlib import Path
        from .support import _Server
        self.root = Path(tempfile.mkdtemp(dir=_TMP))
        self.dest = self.root / 'saved'
        self.dest.mkdir()
        self.data = {}
        for i, color in enumerate(('red', 'blue'), 1):
            name = f'{i}.mp4'
            subprocess.run([PROGRAMS['ffmpeg'], '-v', 'error', '-f', 'lavfi', '-i',
                            f'color=c={color}:size=160x120:rate=10:duration=1', '-f', 'lavfi', '-i',
                            f'sine=frequency={i * 440}:duration=1', '-c:v', 'libx264', '-c:a', 'aac', name],
                           cwd=self.root, check=True)
            self.data['/' + name] = (self.root / name).read_bytes()

        self.ranges = []

        def serve(h, n):
            self.ranges.append(h.headers.get('Range'))
            body = self.data[h.path]
            span = re.fullmatch(r'bytes=(\d+)-(\d*)', h.headers.get('Range', ''))
            h.send_response(206 if span else 200)
            if span:
                a, b = int(span[1]), min(int(span[2] or len(body)), len(body) - 1)
                h.send_header('Content-Range', f'bytes {a}-{b}/{len(body)}')
                body = body[a:b + 1]
            h.send_header('ETag', '"test"')
            h.send_header('Content-Length', str(len(body)))
            h.end_headers()
            h.wfile.write(body)

        self.srv = _Server(serve)
        self.addCleanup(self.srv.close)
        self.settings = core_settings()
        self.manager = core.DownloadManager(lambda: self.settings, lambda t: None, lambda *_: None)

    def task(self, n, title='同名', tag='120p'):
        url = f'http://127.0.0.1:{self.srv.port}/{n}.mp4'
        info = dict(id=str(n), title=title, webpage_url=url, extractor='generic', extractor_key='Generic',
                    formats=[dict(format_id='v', url=url, ext='mp4', vcodec='avc1', acodec='aac')])
        opt = core.QualityOption(tag, tag, 'v', 'video')
        return core.DownloadTask(core.ParsedVideo(url, info, title, '网页', 1, '', [opt]), opt, str(self.dest))

    def verify(self, tasks):
        from pathlib import Path
        from app.history import History
        from app.task_files import output_paths
        history = History(':memory:')
        self.addCleanup(history.conn.close)
        report = [(t.status, Path(t.filepath).name, t.error) for t in tasks], [p for _, p, _ in self.srv.seen]
        self.assertEqual([t.status for t in tasks], [core.DONE] * len(tasks), report)
        self.assertEqual(len({t.filepath for t in tasks}), len(tasks), report)
        for task in tasks:
            source = '/' + task.video.info['id'] + '.mp4'
            self.assertIn(source, report[1])
            self.assertEqual(Path(task.filepath).read_bytes(), self.data[source])
            history.add(task)
            self.assertEqual(history.lookup(task.video.info)[0]['filepath'], task.filepath)
            self.assertEqual(output_paths(task.outputs, ''), [(task.filepath, task.outputs[0]['stamp'])])

    def test_sequential(self):
        for template in ('title_id', 'title_quality'):
            with self.subTest(template=template):
                self.settings.filename_template = template
                self.srv.seen.clear()
                tasks = [self.task(i) for i in (1, 2)]
                for task in tasks:
                    self.manager._download(task)
                self.verify(tasks)
                if template == 'title_quality':
                    self.assertEqual([os.path.basename(t.filepath) for t in tasks], ['同名 [120p].mp4', '同名 [120p] (2).mp4'])

    def test_generic_same_filename(self):
        """网页直链可能把同名文件都解析成 id=same。卡片、队列、历史都不能串。"""
        from pathlib import Path
        from app.history import History, video_key
        from app.task_files import output_paths

        first, second = self.task(1), self.task(2)
        hist = History(':memory:')
        self.addCleanup(hist.conn.close)
        for i, t in enumerate((first, second), 1):
            path = f'/{i}/same.mp4'
            self.data[path] = self.data[f'/{i}.mp4']
            url = f'http://127.0.0.1:{self.srv.port}{path}'
            t.video.url = t.video.info['webpage_url'] = t.video.info['formats'][0]['url'] = url
            t.video.info['id'] = 'same'
            hist.add_parse('video', video_key(t.video.info), '同名', '网页', '', url)
            self.assertEqual(hist.lookup(t.video.info), [])
            self.manager._download(t)
            self.assertEqual(t.status, core.DONE, t.error)
            hist.add(t)
        self.assertEqual((hist.parse_count(), hist.count()), (2, 2))
        for i, t in enumerate((first, second), 1):
            record, = hist.lookup(t.video.info)
            self.assertEqual(record['filepath'], t.filepath)
            self.assertEqual(Path(t.filepath).read_bytes(), self.data[f'/{i}.mp4'])
            self.assertEqual(output_paths(t.outputs, ''), [(t.filepath, t.outputs[0]['stamp'])])

    def test_paused_first_finishes_last(self):
        from unittest import mock
        from app import task_store
        self.settings.filename_template = 'title_quality'
        first, second = self.task(1), self.task(2)
        self.manager.on_update = lambda t: setattr(t, '_stop', 'pause') if t.downloaded else None
        self.manager._download(first)
        self.assertEqual(first.status, core.PAUSED)
        path = self.root / 'tasks.json'
        path.write_text(json.dumps(task_store._snapshot([first])), encoding='utf-8')
        self.manager.on_update = lambda t: None
        self.manager._download(second)
        self.verify([second])
        with mock.patch.object(task_store, 'PATH', str(path)):
            resumed, = task_store.load()
        self.manager._download(resumed)
        self.verify([second, resumed])

    def test_playlet_outputs(self):
        from pathlib import Path
        from app import collection
        from app.history import History
        tasks = []
        history = History(':memory:')
        self.addCleanup(history.conn.close)
        for n, episode, label in [(1, 84, '剧' * 90), (2, 85, '剧' * 90), (1, 84, '另一部剧')]:
            item = dict(id=str(n), url=f'https://www.douyin.com/video/{n}', title=label, episode_number=episode)
            entry, = collection.from_playlist(dict(vd_kind='短剧', entries=[item], playlist_count=85))['entries']
            task = self.task(n)
            self.assertTrue(collection.apply_playlet(task.video.info, entry['playlet']))
            task.video.title = task.video.info['title']
            self.manager._download(task)
            self.assertEqual(task.status, core.DONE, task.error)
            self.assertTrue(Path(task.filepath).name.startswith(f'第{episode}集 '))
            self.assertEqual(history.record(history.add(task))['title'], entry['title'])
            tasks.append(task)
        self.verify(tasks)

    def restart(self, *tasks):
        from app import task_store
        from unittest.mock import patch
        with patch.object(task_store, 'PATH', str(self.root / 'restore.json')):
            self.assertEqual(task_store.save(tasks), len(tasks))
            return task_store.load()

    def test_failed_steps(self):
        from pathlib import Path
        from unittest.mock import patch
        for step, target in [('gif', 'app.gif.make'), ('fix', 'app.extractors.fix_mp4_ctts'),
                             ('save', 'app.task_files._move_new')]:
            for restart in (False, True):
                with self.subTest(step=step, restart=restart):
                    task = self.task(1)
                    task.video.info['extractor_key'] = 'Twitter'
                    if step == 'gif':
                        task.option.convert = 'gif'
                    with patch(target, side_effect=OSError('模拟失败 ' + step)):
                        self.manager._download(task)
                    self.assertEqual(task.status, core.FAILED, task.error)
                    self.assertIn(step, task.error_raw)
                    self.assertEqual(Path(task.filepath).read_bytes(), self.data['/1.mp4'])
                    hits = self.srv.count
                    if restart:
                        task, = self.restart(task)
                        self.assertEqual(task.status, core.FAILED)
                        self.assertIn(step, task.error_raw)
                        self.assertTrue(Path(task.filepath).is_file())
                    self.manager._download(task)
                    self.assertEqual(task.status, core.DONE, task.error)
                    self.assertEqual(self.srv.count, hits)
                    self.assertEqual(Path(task.filepath).parent, self.dest)
                    self.assertEqual(Path(task.filepath).suffix, '.gif' if step == 'gif' else '.mp4')

    def test_retry_does_not_claim_neighbors(self):
        from pathlib import Path
        from unittest.mock import patch
        from app import task_store
        task = self.task(1)
        task.option.convert = 'gif'
        with patch('app.gif.make', side_effect=OSError('转码失败')):
            self.manager._download(task)
        self.assertEqual(task.status, core.FAILED)
        user = Path(task.filepath).with_suffix('.temp.mp4')
        user.write_bytes(b'neighbor')
        task, = self.restart(task)
        self.manager.on_update = lambda t: task_store._snapshot([t])
        self.manager._download(task)
        self.assertEqual(task.status, core.DONE, task.error)
        self.assertTrue(user.exists())
        self.assertEqual(user.read_bytes(), b'neighbor')
        self.assertEqual([o['path'] for o in task.outputs], [task.filepath])

    def test_original_restart(self):
        from unittest.mock import patch
        task = self.task(1, 'restart')
        info = task.video.info
        info['extractor_key'] = 'DouyinShare'
        info['webpage_url'] += '?page'
        info['formats'][0].update(width=3840, height=2160, filesize=520)
        task.option.streams = [('v', 520)]
        task.status = core.FAILED
        task, = self.restart(task)
        self.assertTrue(task.refresh_source)
        self.assertNotIn('url', task.video.info.get('formats', [{}])[0])
        with patch.object(core, 'extract', return_value=info):
            self.manager._reparse(task, task.video.info, core._Logger())
        self.assertEqual(task.video.info['formats'][0]['height'], 2160)

    def test_original_restart_from_older_version(self):
        """2.9.0 存下的失败抖音任务只有身份字段，没有画质记录。升级后重试不能永远报「没拿到原来的画质」。"""
        from unittest.mock import patch

        def saved(title, keep_formats):
            task = self.task(1, title)
            info = task.video.info
            info['extractor_key'] = 'DouyinShare'
            info['webpage_url'] += '?page'
            info['formats'][0].update(width=3840, height=2160, filesize=520)
            task.option.streams = [('v', 520)]
            task.status = core.FAILED
            task, = self.restart(task)
            self.assertTrue(task.refresh_source)
            if not keep_formats:
                # 2.9.0 的存盘内容：_IDENTITY_KEYS 加 vd_source_id、ext、duration，见 fa17df1 的 task_store._snapshot
                task.video.info.pop('formats')
                self.assertLessEqual(set(task.video.info), {*core._IDENTITY_KEYS, 'vd_source_id', 'ext', 'duration'})
            return task, info

        task, info = saved('legacy', False)
        with patch.object(core, 'extract', return_value=info):
            new = self.manager._reparse(task, task.video.info, core._Logger())
        self.assertIs(task.video.info, new)
        self.assertEqual((new['formats'][0]['height'], new['formats'][0]['url']), (2160, info['formats'][0]['url']))
        # 没有画质记录时，作品和格式编号仍要对得上。
        for change in (dict(id='other'), dict(formats=[dict(info['formats'][0], format_id='720p')]),
                       dict(extractor_key='Generic')):
            task, info = saved('legacy-' + next(iter(change)), False)
            old = task.video.info
            with patch.object(core, 'extract', return_value=dict(info, **change)), \
                    self.assertRaises(core.yt().DownloadError):
                self.manager._reparse(task, old, core._Logger())
            self.assertIs(task.video.info, old)
        # 有记录的任务照旧严格比对：宽高、大小任何一项变了都不接着下。
        for change in (dict(height=1080), dict(filesize=40)):
            task, info = saved('strict-' + next(iter(change)), True)
            old = task.video.info
            self.assertEqual(old['formats'][0]['height'], 2160)
            with patch.object(core, 'extract', return_value=dict(info, formats=[dict(info['formats'][0], **change)])), \
                    self.assertRaises(core.yt().DownloadError):
                self.manager._reparse(task, old, core._Logger())
            self.assertIs(task.video.info, old)

    def test_refresh_original(self):
        from unittest.mock import patch
        task = self.task(1, 'original')
        info = task.video.info
        info['extractor_key'] = 'DouyinShare'
        fid = task.option.format
        task.option.streams = [(fid, 0)]
        fmt = dict(format_id=fid, url=info['webpage_url'], width=3840, height=2160, filesize=520)
        info['formats'] = [fmt]
        for change in (dict(formats=[dict(fmt, filesize=40)]), dict(id='other'), dict(formats=[dict(fmt, height=1080)])):
            with patch.object(core, 'extract', return_value=dict(info, **change)), self.assertRaises(core.yt().DownloadError):
                self.manager._reparse(task, info, core._Logger())
        self.assertEqual(task.video.info['formats'][0]['height'], 2160)


    def test_refresh_after_restart(self):
        from pathlib import Path
        from unittest.mock import patch
        for action in ('changed', 'pause', 'cancel', 'same'):
            with self.subTest(action=action):
                task = self.task(1, action)
                task.status = core.FAILED
                task.cloud = True
                task.video.info['webpage_url'] += '?page'
                partial = Path(task.files.temp(str(self.dest / (action + '.mp4'))) + '.part')
                partial.write_bytes(b'owned')
                task.files.remember(str(partial))
                task, = self.restart(task)
                self.assertTrue(task.refresh_source)
                other = self.dest / ('user-' + action)
                other.write_bytes(b'user')
                calls = self.srv.count

                def reparse(*a, **kw):
                    if action in ('cancel', 'pause'):
                        task._stop = action
                        raise OSError('模拟网络中断')
                    return self.task(2 if action == 'changed' else 1).video.info
                with patch.object(core, 'extract', reparse):
                    self.manager._download(task)
                self.assertEqual(other.read_bytes(), b'user')
                if action == 'same':
                    self.assertEqual(task.status, core.DONE, task.error)
                    self.assertEqual(Path(task.filepath).read_bytes(), self.data['/1.mp4'])
                    continue
                self.assertEqual(task.status, {'changed': core.FAILED, 'pause': core.PAUSED, 'cancel': core.CANCELED}[action])
                self.assertFalse(task.outputs)
                self.assertEqual(self.srv.count, calls)
                self.assertEqual(partial.exists(), action != 'cancel')
                if action == 'changed':
                    self.assertIn('作品', task.error_raw)

    def test_failed_partial(self):
        from pathlib import Path
        from unittest.mock import patch
        for restart in (False, True):
            with self.subTest(restart=restart):
                self.ranges.clear()
                task = self.task(1)
                self.settings.connections = 1
                import yt_dlp
                def fail(_ydl, name, *args, **kwargs):
                    Path(name + '.part').write_bytes(self.data['/1.mp4'][:1024])
                    raise OSError('模拟半途失败')
                with patch.object(yt_dlp.YoutubeDL, 'dl', fail):
                    self.manager._download(task)
                self.assertEqual(task.status, core.FAILED, task.error)
                self.assertIn('半途', task.error_raw)
                self.assertTrue(list(self.dest.glob('.vd-*/*.part')))
                if restart:
                    task, = self.restart(task)
                    self.assertEqual(task.status, core.FAILED)
                self.manager._download(task)
                self.verify([task])
                self.assertIn('bytes=1024-' + str(len(self.data['/1.mp4']) - 1), self.ranges)

    @needs('PySide6')
    def test_failed_retry_queue(self):
        from pathlib import Path
        from unittest.mock import patch, Mock
        from app import task_events
        from app.cloud_ui import CloudMixin
        from app.history import History
        source = self.task(2)
        source.cloud, source.cloud_account = True, 'test'
        history = History(':memory:')
        self.addCleanup(history.conn.close)
        sent = []
        host = Mock(history=history)
        host._batch_done = 0
        host._bg = lambda work, *a: work()
        host._task_path = lambda t: t.filepath
        host.cloud_account.return_value = 'test'
        host.cloud_upload_task = lambda task: CloudMixin.cloud_upload_task(host, task)
        host._cloud_add = lambda paths, *_: sent.extend(paths)
        with patch('app.task_files._move_new', side_effect=OSError('已占用')):
            self.manager._download(source)
        source.video.info['formats'][0]['url'] += '?token=DEMO_ONLY'
        task, = self.restart(source)
        self.assertNotIn('DEMO_ONLY', (self.root / 'restore.json').read_text('utf-8'))
        self.assertEqual(task.status, core.FAILED)
        previous = {}
        def update():
            task_events.advance(previous, task, lambda t, old: task_events.on_status_changed(host, t, old, None))
        update()
        self.assertFalse(sent)
        user = self.dest / Path(task.filepath).name
        user.write_bytes(b'old')
        hits = self.srv.count
        self.manager._download(task)
        update()
        update()
        self.assertEqual(task.status, core.DONE, task.error)
        self.assertEqual(self.srv.count, hits)
        self.assertEqual(sent, [(task.filepath, task.outputs[0]['stamp'])])
        self.assertEqual(host._batch_done, 1)
        self.assertEqual(len(history.lookup(task.video.info)), 1)
        self.assertEqual(user.read_bytes(), b'old')
        self.assertEqual(Path(task.filepath).read_bytes(), self.data['/2.mp4'])

    def test_failed_neighbors(self):
        from pathlib import Path
        from unittest.mock import patch
        tasks = [self.task(i) for i in (1, 2)]
        with patch('app.task_files._move_new', side_effect=OSError('移出失败')):
            for task in tasks:
                self.manager._download(task)
        a, b = self.restart(*tasks)
        other = self.dest / (Path(a.filepath).parent.name + '-other')
        other.mkdir()
        user = other / Path(a.filepath).name
        user.write_bytes(b'other')
        p = Path(a.filepath)
        p.write_bytes(b'replaced')
        self.manager._download(a)
        self.assertEqual(a.status, core.FAILED)
        self.manager.cancel(a)
        self.assertEqual((p.read_bytes(), user.read_bytes()), (b'replaced', b'other'))
        self.assertEqual(Path(b.filepath).read_bytes(), self.data['/2.mp4'])
        self.manager.restore(b)
        self.assertTrue(self.manager.remove(b))
        self.assertTrue(Path(b.filepath).exists())
        b.video.info['id'] = 'changed'
        self.manager._download(b)
        self.assertEqual(b.status, core.FAILED)
        self.assertTrue(Path(b.filepath).exists())

    def test_competing_and_restart(self):
        import hashlib
        from concurrent.futures import ThreadPoolExecutor
        from pathlib import Path
        from unittest import mock
        from app import task_store
        from app.task_files import signature
        neighbors = [self.dest / name for name in ('同名 [120p].mp4', '同名 [120p].mp4.keep',
                     '同名 [120p].mp4.part', '同名 [120p].zh.srt', '同名 [120p].jpg', '旁边.txt')]
        for p in neighbors:
            p.write_bytes(p.name.encode())

        def snapshot():
            return [(signature(p), hashlib.sha256(p.read_bytes()).hexdigest()) for p in neighbors]
        before = snapshot()
        for titles in [('同名', '同名'), ('剧' * 85 + '1', '剧' * 85 + '2'), ('a:b', 'a：b')]:
            tasks = [self.task(i, title) for i, title in enumerate(titles, 1)]
            tasks[0].overwrite = True
            with ThreadPoolExecutor(2) as pool:
                list(pool.map(self.manager._download, tasks))
            self.verify(tasks)
        first = self.task(1, tag='360p')
        self.manager._download(first)
        self.verify([first])
        neighbors.append(Path(first.filepath))
        self.assertEqual(snapshot()[:-1], before)
        before = snapshot()
        for stop in ('cancel', 'pause'):
            task = self.task(2)
            self.manager.on_update = lambda t: setattr(t, '_stop', stop) if t.downloaded else None
            self.manager._download(task)
            self.assertEqual(task.status, core.CANCELED if stop == 'cancel' else core.PAUSED)
            if stop == 'pause':
                path = self.root / 'tasks.json'
                path.write_text(json.dumps(task_store._snapshot([task])), encoding='utf-8')
                with mock.patch.object(task_store, 'PATH', str(path)):
                    resumed, = task_store.load()
                self.manager.on_update = lambda t: None
                self.manager._download(resumed)
                self.verify([resumed])
            self.assertEqual(snapshot(), before)
        self.assertFalse(list(self.dest.glob('.vd-*')))

    def test_replaced_before_publish(self):
        from pathlib import Path
        from unittest.mock import patch
        task = self.task(1)
        changed = []

        def replace(t, _):
            p = Path(t.filepath)
            p.write_bytes(b'user replacement')
            t.files.collect()  # 退出保存进度时，也不能把替换品重新认领
            changed.append(p)

        with patch.object(self.manager, '_download_extras', replace):
            self.manager._download(task)
        self.assertEqual(task.status, core.FAILED)
        self.assertFalse(task.outputs)
        task.files.cleanup()
        self.assertEqual(changed[0].read_bytes(), b'user replacement')

    def test_cancel_danmaku(self):
        from pathlib import Path
        from unittest.mock import patch
        from app import danmaku
        from .render import DanmakuAreaTest
        for stop in ('cancel', 'pause', 'replace'):
            task = self.task(1, title=stop)
            url = task.video.url.rsplit('/', 1)[0]
            task.video.info.update(subtitles={'danmaku': [{'url': url + '/dm.xml', 'ext': 'xml'}]})
            self.data['/dm.xml'] = DanmakuAreaTest.XML.encode()
            self.settings.save_danmaku = self.settings.burn_danmaku = True

            def interrupt(*args, **kwargs):
                if stop == 'replace':
                    Path(task.danmaku_xml).write_bytes(b'user')
                task._stop = 'pause' if stop == 'pause' else 'cancel'
                raise InterruptedError()

            with patch.object(danmaku, 'burn', interrupt):
                self.manager._download(task)
            self.assertEqual(task.status, core.PAUSED if stop == 'pause' else core.CANCELED, task.error)
            if stop == 'replace':
                self.assertEqual(Path(task.danmaku_xml).read_bytes(), b'user')
                continue
            if stop == 'cancel':
                self.assertFalse(list(self.dest.glob('.vd-*')))
            task._stop = None
            self.settings.save_danmaku = False
            self.manager._download(task)
            self.assertEqual(task.status, core.DONE, task.error)
            self.assertEqual(Path(task.filepath).read_bytes(), self.data['/1.mp4'])
            self.assertFalse(task.danmaku_xml)
            self.assertFalse(list(self.dest.glob('.vd-*')))

    def test_cancel_blocked_subtitle_runs_next(self):
        import threading
        import time
        from pathlib import Path
        from .support import _Server
        reached, release, done = (threading.Event() for _ in range(3))
        part = b'1\n00:00:00,000 --> 00:00:00,100\n' + b'x' * 8192

        def serve(h, n):
            h.send_response(200)
            h.send_header('Content-Length', str(len(part) + 2))
            h.end_headers()
            h.wfile.write(part)
            if n == 2:
                reached.set()
            release.wait(12)
            h.wfile.write(b'\n\n')
        server = _Server(serve)
        self.addCleanup(server.close)
        self.settings.max_concurrent = 2
        self.settings.embed_subs = False
        first, second, last = self.task(1), self.task(2), self.task(1)
        old = self.dest / '同名 [120p].mp4'
        old.write_bytes(b'mine')
        for task in (first, second):
            task.video.info['subtitles'] = {'zh': [{'url': f'http://127.0.0.1:{server.port}/sub.srt', 'ext': 'srt'}]}
        self.manager.on_update = lambda t: done.set() if t is last and t.status == core.DONE else None
        try:
            for task in (first, second, last):
                self.manager.add(task)
            self.assertTrue(reached.wait(6), (first.error, second.error))
            self.assertEqual(last.status, core.QUEUED)
            partial = Path(first.filepath).with_suffix('.zh.srt.part')
            for _ in range(100):
                if partial.exists():
                    break
                time.sleep(0.01)
            self.assertTrue(partial.exists())
            self.manager.cancel(first)
            self.assertTrue(first._settled.wait(2))
            self.assertEqual(first.status, core.CANCELED)
            self.assertTrue(done.wait(4), last.error)
            self.assertEqual(Path(last.filepath).read_bytes(), self.data['/1.mp4'])
            self.assertEqual(Path(second.filepath).read_bytes(), self.data['/2.mp4'])
            self.assertFalse(partial.exists())
        finally:
            release.set()
            for task in (first, second, last):
                task._settled.wait(8)
        self.assertEqual(second.status, core.DONE, second.error)
        self.assertEqual(Path(second.filepath).with_suffix('.zh.srt').read_bytes(), part + b'\n\n')
        self.assertEqual(old.read_bytes(), b'mine')
        self.assertEqual(server.count, 2)
        self.assertFalse(list(self.dest.glob('.vd-*')))

    def test_subtitle_offline_has_limited_retries(self):
        from pathlib import Path
        from unittest.mock import patch
        from .support import _Server
        server = _Server(lambda h, n: h.send_error(503))
        self.addCleanup(server.close)
        task = self.task(1)
        task.video.info['subtitles'] = {'zh': [{'url': f'http://127.0.0.1:{server.port}/sub.srt', 'ext': 'srt'}]}
        with patch.object(core, '_retry_sleep', lambda n: 0):
            self.manager._download(task)
        self.assertEqual(task.status, core.DONE, task.error)
        self.assertEqual(Path(task.filepath).read_bytes(), self.data['/1.mp4'])
        self.assertIn(server.count, (2, 3))
        self.assertFalse(task.attachments)

    def test_resume_does_not_claim_unrelated_subtitle(self):
        self._resume_with_neighbor('before', '.zh.srt.part')

    def test_resume_preserves_subtitle_added_while_waiting_for_slot(self):
        self._resume_with_neighbor('slot', '.zh.srt.part')

    def test_resume_preserves_subtitle_added_during_playlist_read(self):
        self._resume_with_neighbor('manifest', '.zh.srt')

    def _resume_with_neighbor(self, when, suffix):
        from pathlib import Path
        from unittest.mock import patch
        task = self.task(1)
        self.settings.embed_subs = False
        self.data['/sub.srt'] = b'1\n00:00:00,000 --> 00:00:00,100\ntext\n\n'
        url = task.video.url.rsplit('/', 1)[0] + '/sub.srt'
        task.video.info['subtitles'] = {'zh': [{'url': url, 'ext': 'srt'}]}

        def pause(t, _):
            t._stop = 'pause'
            raise core.yt().DownloadCancelled()
        with patch.object(self.manager, '_download_extras', pause):
            self.manager._download(task)
        self.assertEqual(task.status, core.PAUSED)
        neighbor = Path(task.filepath).with_suffix(suffix)

        def place(fn):
            def wrapped(*args, **kwargs):
                value = fn(*args, **kwargs)
                neighbor.write_bytes(b'mine')
                return value
            return wrapped

        task._stop = None
        if when == 'before':
            neighbor.write_bytes(b'mine')
            self.manager._download(task)
        else:
            target, name = (self.manager, '_network_again') if when == 'slot' else (core, 'fix_hls_subs')
            with patch.object(target, name, place(getattr(target, name))):
                self.manager._download(task)
        self.assertEqual(task.status, core.DONE, task.error)
        self.assertEqual(Path(task.filepath).read_bytes(), self.data['/1.mp4'])
        self.assertTrue(neighbor.exists())
        self.assertEqual(neighbor.read_bytes(), b'mine')
        self.assertFalse(task.attachments)

    def test_stalled_second_subtitle_keeps_video_and_first_subtitle(self):
        import threading
        from pathlib import Path
        from .support import _Server
        release = threading.Event()
        subtitle = b'1\n00:00:00,000 --> 00:00:00,100\ntext\n\n'

        def serve(h, n):
            h.send_response(200)
            h.send_header('Content-Length', str(len(subtitle)))
            h.end_headers()
            if n == 2:
                release.wait(10)
            h.wfile.write(subtitle)
        server = _Server(serve)
        self.addCleanup(server.close)
        self.settings.embed_subs = False
        self.settings.sub_langs = 'all'
        self.manager._EXTRA_IDLE = 0.8
        task = self.task(1)
        task.video.info['subtitles'] = {lang: [{'url': f'http://127.0.0.1:{server.port}/{lang}.srt', 'ext': 'srt'}]
                                        for lang in ('zh', 'en')}
        try:
            self.manager.add(task)
            self.assertTrue(task._settled.wait(5))
            self.assertEqual(task.status, core.DONE, task.error)
            self.assertEqual(Path(task.filepath).read_bytes(), self.data['/1.mp4'])
            self.assertEqual(server.count, 2)
            self.assertEqual(len(task.attachments), 1)
            self.assertEqual(Path(next(iter(task.attachments))).read_bytes(), subtitle)
        finally:
            release.set()
            task._settled.wait(8)

    INLINE = '1\n00:00:00,000 --> 00:00:00,100\n正文内嵌的字幕\n\n'
    REMOTE = b'1\n00:00:00,000 --> 00:00:00,100\ntext\n\n'

    def _inline_subtitle_task(self):
        """zh 的正文就在解析结果里（B 站 CC/AI 字幕），yt-dlp 直接写文件，不经过下载器、没有进度回调。
        en 走下载器，第一次请求只收到响应头就卡住。"""
        import threading
        from .support import _Server
        reached, release = threading.Event(), threading.Event()

        def serve(h, n):
            h.send_response(200)
            h.send_header('Content-Length', str(len(self.REMOTE)))
            h.end_headers()
            if n == 1:
                reached.set()
                release.wait(10)
            h.wfile.write(self.REMOTE)
        server = _Server(serve)
        self.addCleanup(server.close)
        self.addCleanup(release.set)
        self.settings.embed_subs = False
        self.settings.sub_langs = 'all'
        task = self.task(1)
        task.video.info['subtitles'] = {'zh': [{'ext': 'srt', 'data': self.INLINE}],
                                        'en': [{'url': f'http://127.0.0.1:{server.port}/en.srt', 'ext': 'srt'}]}
        return task, reached, release

    def _inline_written(self):
        written = list(self.dest.glob('.vd-*/*.zh.srt'))
        self.assertEqual([p.read_bytes() for p in written], [self.INLINE.encode()])
        return written[0]

    def _delivered(self, task, *suffixes):
        from pathlib import Path
        video = Path(task.filepath)
        self.assertEqual(task.status, core.DONE, task.error)
        self.assertEqual(video.read_bytes(), self.data['/1.mp4'])
        want = {str(video.with_suffix(s)): {'.zh.srt': self.INLINE.encode(), '.en.srt': self.REMOTE}[s] for s in suffixes}
        self.assertEqual({p: Path(p).read_bytes() for p in task.attachments}, want)
        self.assertEqual(sorted(o['path'] for o in task.outputs), sorted([str(video), *want]))
        self.assertEqual(sorted(str(p) for p in self.dest.rglob('*')), sorted([str(video), *want]))

    def test_cancel_removes_inline_subtitle(self):
        for paused_first in (False, True):
            with self.subTest(paused_first=paused_first):
                task, reached, release = self._inline_subtitle_task()
                self.manager.add(task)
                try:
                    self.assertTrue(reached.wait(6), task.error)
                    self._inline_written()
                    if paused_first:
                        self.manager.pause_for_exit()
                        self.assertTrue(task._settled.wait(4))
                        self.assertEqual(task.status, core.PAUSED)
                        self._inline_written()
                    self.manager.cancel(task)
                    self.assertTrue(task._settled.wait(4))
                finally:
                    release.set()
                    task._settled.wait(8)
                self.assertEqual(task.status, core.CANCELED)
                self.assertEqual([str(p) for p in self.dest.rglob('*')], [])

    def test_exit_pause_keeps_inline_subtitle(self):
        self._exit_pause_inline(restart=False)

    def test_exit_pause_keeps_inline_subtitle_after_restart(self):
        self._exit_pause_inline(restart=True)

    def _exit_pause_inline(self, restart):
        task, reached, release = self._inline_subtitle_task()
        self.manager.add(task)
        try:
            self.assertTrue(reached.wait(6), task.error)
            self._inline_written()
            self.manager.pause_for_exit()
            self.assertTrue(task._settled.wait(4))
            self.assertEqual(task.status, core.PAUSED)
            self._inline_written()
            release.set()
            if restart:
                task, = self.restart(task)
                self.assertEqual(task.status, core.PAUSED)
                self.manager._download(task)
            else:
                self.manager.resume(task)
                self.assertTrue(task._settled.wait(8))
        finally:
            release.set()
            task._settled.wait(8)
        self._delivered(task, '.zh.srt', '.en.srt')

    def test_stalled_subtitle_keeps_inline_subtitle(self):
        self.manager._EXTRA_IDLE = 0.8
        task, reached, release = self._inline_subtitle_task()
        self.manager.add(task)
        try:
            self.assertTrue(task._settled.wait(6))
        finally:
            release.set()
            task._settled.wait(8)
        self._delivered(task, '.zh.srt')

    def test_replaced_inline_subtitle_is_left_alone(self):
        """临时目录里同名但内容不同的字幕是别人放的：不认领、不交付、不删除。"""
        from pathlib import Path
        for action in ('cancel', 'stall'):
            with self.subTest(action=action):
                self.manager._EXTRA_IDLE = 30 if action == 'cancel' else 1.5
                task, reached, release = self._inline_subtitle_task()
                task.video.title = task.video.info['title'] = action
                self.manager.add(task)
                try:
                    self.assertTrue(reached.wait(6), task.error)
                    other = self._inline_written()
                    other.write_bytes(b'mine')
                    if action == 'cancel':
                        self.manager.cancel(task)
                    self.assertTrue(task._settled.wait(6))
                finally:
                    release.set()
                    task._settled.wait(8)
                self.assertEqual(other.read_bytes(), b'mine')
                if action == 'cancel':
                    self.assertEqual(task.status, core.CANCELED)
                    self.assertEqual([str(p) for p in self.dest.rglob('*') if p.is_file()], [str(other)])
                else:
                    self.assertEqual(task.status, core.DONE, task.error)
                    self.assertEqual(Path(task.filepath).read_bytes(), self.data['/1.mp4'])
                    self.assertFalse(task.attachments)
                    self.assertEqual([o['path'] for o in task.outputs], [task.filepath])
                other.unlink()
                other.parent.rmdir()

    def test_resume_does_not_claim_unrelated_inline_subtitle(self):
        """暂停期间别人在临时目录放了同名字幕：继续后跳过这条，文件原样保留。"""
        from pathlib import Path
        from unittest.mock import patch
        task = self.task(1)
        self.settings.embed_subs = False
        task.video.info['subtitles'] = {'zh': [{'ext': 'srt', 'data': self.INLINE}]}

        def pause(t, _):
            t._stop = 'pause'
            raise core.yt().DownloadCancelled()
        with patch.object(self.manager, '_download_extras', pause):
            self.manager._download(task)
        self.assertEqual(task.status, core.PAUSED)
        neighbor = Path(task.filepath).with_suffix('.zh.srt')
        neighbor.write_bytes(b'mine')
        task._stop = None
        self.manager._download(task)
        self.assertEqual(task.status, core.DONE, task.error)
        self.assertEqual(Path(task.filepath).read_bytes(), self.data['/1.mp4'])
        self.assertEqual(neighbor.read_bytes(), b'mine')
        self.assertFalse(task.attachments)

    def test_burn_resumes_without_redownload(self):
        from pathlib import Path
        from unittest.mock import patch
        from app import danmaku
        from .render import DanmakuAreaTest
        self.settings.keep_original = False
        self.settings.save_danmaku = self.settings.burn_danmaku = True
        self.data['/dm.xml'] = DanmakuAreaTest.XML.encode()
        task = self.task(1)
        task.save_danmaku = True
        url = task.video.url.rsplit('/', 1)[0]
        task.video.info.update(duration=1, subtitles={'danmaku': [{'url': url + '/dm.xml', 'ext': 'xml'}]})

        def pause(*a, **kw):
            task._stop = 'pause'
            raise InterruptedError()
        with patch.object(danmaku, 'burn', pause):
            self.manager._download(task)
        self.assertEqual(task.status, core.PAUSED)
        hits = self.srv.count
        task, = self.restart(task)
        video = Path(task.filepath)
        neighbor = video.with_name(video.stem + core.BURNED_MARK + '.mp4')
        neighbor.write_bytes(b'user')
        os.utime(neighbor, (1000000000, 1000000000))
        self.manager._download(task)
        self.assertEqual(task.status, core.FAILED)
        self.assertEqual(neighbor.read_bytes(), b'user')
        self.assertTrue(video.exists())
        neighbor.rename(self.dest / 'user.mp4')
        self.manager._download(task)
        self.assertEqual(task.status, core.DONE, task.error)
        self.assertEqual(self.srv.count, hits)
        self.assertTrue(task.danmaku_xml)
        self.assertEqual(Path(task.danmaku_xml).read_bytes(), self.data['/dm.xml'])
        self.assertEqual(task.filepath, task.burned_path)
        self.assertFalse(list(self.dest.glob('.vd-*')))

    def test_embedded_after_burn_restart(self):
        from pathlib import Path
        from unittest.mock import patch
        from .render import DanmakuAreaTest
        self.settings.keep_original = False
        self.settings.save_danmaku = self.settings.burn_danmaku = True
        self.settings.save_subs = self.settings.embed_subs = True
        self.data['/dm.xml'] = DanmakuAreaTest.XML.encode()
        self.data['/1.srt'] = b'1\n00:00:00,000 --> 00:00:00,500\nTest\n'
        task = self.task(1)
        task.save_danmaku = task.save_subs = True
        url = task.video.url.rsplit('/', 1)[0]
        task.video.info.update(duration=1, subtitles={'danmaku': [{'url': url + '/dm.xml', 'ext': 'xml'}],
                                                     'zh': [{'url': url + '/1.srt', 'ext': 'srt'}]})

        def pause(*a, **kw):
            task._stop = 'pause'
            raise InterruptedError()
        with patch('app.proc_job.run_ffmpeg', pause):
            self.manager._download(task)
        self.assertEqual(task.status, core.PAUSED, task.error_raw)
        self.assertTrue(task.burned_path)
        neighbor = Path(task.filepath).with_suffix('.temp.mp4')
        neighbor.write_bytes(b'neighbor')
        hits = self.srv.count
        task, = self.restart(task)
        self.manager._download(task)
        self.assertEqual(task.status, core.DONE, task.error_raw)
        self.assertTrue(task.subs_embedded)
        self.assertEqual(self.srv.count, hits)
        self.assertTrue(neighbor.exists())
        self.assertEqual(neighbor.read_bytes(), b'neighbor')
        self.assertEqual(Path(task.danmaku_xml).read_bytes(), self.data['/dm.xml'])

    def test_burned_group_after_restart(self):
        from pathlib import Path
        from unittest.mock import patch
        from .render import DanmakuAreaTest
        self.settings.embed_cover = self.settings.keep_original = False
        self.settings.save_danmaku = self.settings.burn_danmaku = True
        self.settings.filename_template = 'title_quality'
        self.data['/dm.xml'] = DanmakuAreaTest.XML.encode()
        self.data['/1.jpg'] = subprocess.check_output([PROGRAMS['ffmpeg'], '-v', 'error', '-i', self.root / '1.mp4',
                                                      '-frames:v', '1', '-f', 'mjpeg', '-'])
        for restart in (False, True):
            with self.subTest(restart=restart):
                title = '重开' if restart else '直接'
                task = self.task(1, title)
                base = title + ' [120p]'
                neighbor = self.dest / (base + '.jpg')
                neighbor.write_bytes(b'user')
                task.save_cover = task.save_danmaku = True
                url = task.video.url.rsplit('/', 1)[0]
                task.video.info.update(thumbnail=url + '/1.jpg', duration=1,
                                       subtitles={'danmaku': [{'url': url + '/dm.xml', 'ext': 'xml'}]})
                if restart:
                    # 只让最后移到下载目录这一步失败，不干扰工作目录内的弹幕、字幕安全改名。
                    from app import task_files
                    move = task_files._move_new

                    def block_publish(src, dst):
                        if Path(dst).parent == self.dest:
                            raise OSError('暂时不能移出')
                        move(src, dst)
                    with patch('app.task_files._move_new', side_effect=block_publish):
                        self.manager._download(task)
                    self.assertEqual(task.status, core.FAILED)
                    self.assertEqual(Path(task.danmaku_xml).stem, Path(task.burned_path).stem)
                    self.assertIn('暂时不能移出', task.error_raw)
                    hits = self.srv.count
                    task, = self.restart(task)
                self.manager._download(task)
                self.assertEqual(task.status, core.DONE, task.error_raw)
                if restart:
                    self.assertEqual(self.srv.count, hits)
                video = self.dest / (base + ' (2)' + core.BURNED_MARK + '.mp4')
                cover = self.dest / (base + ' (2).jpg')
                self.assertEqual(Path(task.filepath), video)
                self.assertEqual(Path(task.burned_path), video)
                self.assertEqual({Path(o['path']) for o in task.outputs}, {video, cover})
                self.assertEqual(Path(task.danmaku_xml).stem, video.stem)
                self.assertEqual(Path(task.danmaku_xml).read_bytes(), self.data['/dm.xml'])
                self.assertEqual(cover.read_bytes(), self.data['/1.jpg'])
                self.assertEqual(neighbor.read_bytes(), b'user')

    def test_interrupted_cover(self):
        """封面先下好，视频中途取消或暂停。只清理这次确实写入且没变的封面。"""
        from pathlib import Path
        self.settings.embed_cover = False
        self.data['/1.jpg'] = subprocess.check_output([PROGRAMS['ffmpeg'], '-v', 'error', '-i', self.root / '1.mp4',
                                                       '-frames:v', '1', '-f', 'mjpeg', '-'])
        for stop in ('cancel', 'pause', 'replace'):
            task = self.task(1, title=stop)
            task.save_cover = True
            task.video.info.update(thumbnail=task.video.url.rsplit('/', 1)[0] + '/1.jpg')
            changed = []

            def interrupt(t):
                if not t.downloaded or t._stop:
                    return
                t._stop = 'pause' if stop == 'pause' else 'cancel'
                if stop == 'replace':
                    cover, = self.dest.glob('.vd-*/replace*.jpg')
                    cover.write_bytes(b'user replacement')
                    changed.append(cover)

            self.manager.on_update = interrupt
            self.manager._download(task)
            if stop == 'pause':
                self.assertEqual(task.status, core.PAUSED)
                task._stop = None
                self.manager.on_update = lambda t: None
                self.manager._download(task)
                self.assertEqual(task.status, core.DONE, task.error)
                self.assertEqual(Path(task.filepath).with_suffix('.jpg').read_bytes(), self.data['/1.jpg'])
            else:
                self.assertEqual(task.status, core.CANCELED)
            if stop == 'replace':
                self.assertEqual(changed[0].read_bytes(), b'user replacement')
            else:
                self.assertFalse(list(self.dest.glob('.vd-*')), stop)

    @needs('PySide6')
    def test_sidecars_and_backup(self):
        from pathlib import Path
        from app.cloud_ui import CloudMixin
        task = self.task(1)
        url = task.video.url.rsplit('/', 1)[0]
        self.settings.embed_cover = False
        task.save_cover = True
        task.video.info.update(thumbnail=url + '/1.jpg', subtitles={'zh': [{'url': url + '/1.srt', 'ext': 'srt'}]})
        self.data['/1.srt'] = b'1\n00:00:00,000 --> 00:00:00,500\nTest\n'
        self.data['/1.jpg'] = subprocess.check_output([PROGRAMS['ffmpeg'], '-v', 'error', '-i', self.root / '1.mp4',
                                                     '-frames:v', '1', '-f', 'mjpeg', '-'])
        user = self.dest / '同名 [120p].zh.srt'
        user.write_bytes(b'user')
        self.manager._download(task)
        self.assertEqual(task.status, core.DONE, task.error)
        self.assertEqual(user.read_bytes(), b'user')
        sent = {}
        host = types.SimpleNamespace(_task_path=lambda t: t.filepath, _cloud_refresh_task=lambda *_: None,
                                     _cloud_add=lambda paths, *_: sent.update((Path(p), Path(p).read_bytes()) for p, _ in paths))
        CloudMixin.cloud_upload_task(host, task)
        self.assertEqual(sent, {self.dest / ('同名 [120p] (2)' + ext): self.data['/1' + src]
                                for ext, src in [('.mp4', '.mp4'), ('.jpg', '.jpg'), ('.zh.srt', '.srt')]})


class DirectMediaTest(unittest.TestCase):
    def setUp(self):
        from app.core import direct_media
        self.media = direct_media
        self.fmt = dict(format_id='id', url='https://media.example.org/file.mp4', ext='mp4',
                        vcodec='avc1', acodec='mp4a', protocol='https')
        self.opt = core.QualityOption('HD', 'HD', 'id', 'video', streams=[('id', 10)])

    def test_refuse(self):
        for field in ('is_live', 'has_drm', 'cookies', 'manifest_url', 'fragments', 'requires_login',
                      'fragment_base_url', 'requested_fragments', 'is_private'):
            for info in ({field: True, 'formats': [self.fmt]}, {'formats': [dict(self.fmt, **{field: True})]}):
                self.assertFalse(self.media.candidate(info, self.opt), field)
        for change in (dict(acodec='none'), dict(vcodec='none'), dict(protocol='m3u8_native'),
                       dict(http_headers={'Authorization': 'dummy'}), dict(http_headers={'Cookie': 'fake'}),
                       dict(http_headers={'X-Custom': 'required'}), dict(http_headers={'Referer': 'required'})):
            self.assertFalse(self.media.candidate(dict(formats=[dict(self.fmt, **change)]), self.opt))
        for tail in ('index.m3u8', 'master.mpd', '1.ts', 'part.m4s', 'x.mp4?sign=demo', 'x.mp4?expires=1',
                     'auth/private.mp4', 'token/abc.mp4', 'private/123.mp4', 'x.mp4#fragment', 'a%2Fb.mp4',
                     '1e7d06f5f3ae703c4d122a40bef586c1/a.mp4', 'a.mp4\nbad'):
            fmt = dict(self.fmt, url='https://media.example.org/' + tail)
            self.assertFalse(self.media.candidate(dict(formats=[fmt]), self.opt), tail)
        for addr in ('file:///a.mp4', 'http://localhost/a.mp4', 'https://127.0.0.1/a.mp4',
                     'https://person@media.example.org/a.mp4', 'https://cdn.local/a.mp4'):
            self.assertFalse(self.media.candidate(dict(formats=[dict(self.fmt, url=addr)]), self.opt))
        for info in (dict(availability='needs_auth'), dict(http_headers={'Origin': 'site'})):
            self.assertFalse(self.media.candidate(dict(info, formats=[self.fmt]), self.opt))
        self.assertFalse(self.media.candidate(dict(formats=[self.fmt, self.fmt]), self.opt))
        for opt in core.build_options(dict(formats=[self.fmt])):
            if opt.convert:
                self.assertFalse(self.media.candidate(dict(formats=[self.fmt]), opt))
        self.opt.streams.append(('other', 20))
        self.assertFalse(self.media.candidate(dict(formats=[self.fmt]), self.opt))

    @needs_program('ffmpeg')
    def test_public_page_and_selection(self):
        import http.client
        from pathlib import Path
        from unittest.mock import patch
        from .support import _Server
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        import parse_results
        folder = Path(tempfile.mkdtemp(dir=_TMP))
        def ff(*args):
            subprocess.run([PROGRAMS['ffmpeg'], '-v', 'error', *args], cwd=folder, check=True)
        ff('-f', 'lavfi', '-i', 'sine=duration=1', '-c:a', 'aac', '-movflags', '+faststart', 'song.m4a')
        for height in (120, 240):
            ff('-f', 'lavfi', '-i', f'color=size=320x{height}:rate=8:duration=1', '-i', 'song.m4a',
               '-c:v', 'libx264', '-c:a', 'copy', '-movflags', '+faststart', f'{height}.mp4')
        ff('-i', '120.mp4', '-c', 'copy', '-an', '-movflags', '+faststart', 'silent.mp4')
        ff('-i', '120.mp4', '-c:v', 'libvpx', '-c:a', 'libopus', 'both.webm')
        ff('-i', 'both.webm', '-c:v', 'copy', '-an', 'silent.webm')
        webm = (folder / 'both.webm').read_bytes()
        (folder / 'init.webm').write_bytes(webm[:webm.index(b'\x1f\x43\xb6\x75')])
        ff('-i', 'song.m4a', '-metadata', 'comment=' + 'a' * 100, '-c:a', 'libmp3lame', 'song.mp3')
        mp3 = (folder / 'song.mp3').read_bytes()
        self.assertEqual(mp3[:3], b'ID3')
        tag_size = 10 + sum(n << (21 - 7 * i) for i, n in enumerate(mp3[6:10]))
        (folder / 'tag.mp3').write_bytes(mp3[:tag_size])
        self.assertGreater(tag_size, 64)
        for name in ('120.mp4', 'song.m4a'):
            data = (folder / name).read_bytes()
            init = data[:data.index(b'mdat') - 4]
            self.assertIn(b'moov', init)
            (folder / ('header' + name[-4:])).write_bytes(init)
        page = b'<video><source src="/120.mp4"><source src="/240.mp4"></video><audio src="/song.m4a"></audio>'
        headers = []
        status = 200
        def serve(h, n):
            name = h.path.lstrip('/')
            headers.append({k.lower() for k in h.headers})
            body = (folder / name).read_bytes() if name and status == 200 else page
            h.send_response(status if name and status < 600 else 200)
            mime = {'m4a': 'audio/mp4', 'mp3': 'audio/mpeg', 'webm': 'video/webm', 'mp4': 'video/mp4'}
            h.send_header('Content-Type', mime.get(name.rsplit('.', 1)[-1], 'text/html'))
            h.send_header('Content-Length', str(len(body)))
            if status == 302:
                h.send_header('Location', '/120.mp4')
            h.end_headers()
            h.wfile.write(body)
        srv = _Server(serve)
        self.addCleanup(srv.close)
        def connection(*a):
            return http.client.HTTPConnection('127.0.0.1', srv.port, timeout=3)
        def fetch(path):
            conn = connection()
            try:
                conn.request('GET', path)
                return conn.getresponse().read()
            finally:
                conn.close()
        names = re.findall(r'src="/([^"]+)"', fetch('/').decode())
        fmts = [dict(self.fmt, format_id=str(i), url='https://media.example.org/' + name,
                     height=(120, 240, 0)[i], ext=name.split('.')[-1], vcodec='none' if i == 2 else 'avc1')
                for i, name in enumerate(names)]
        info = dict(formats=fmts)
        options = [o for o in core.build_options(info) if not o.convert]
        self.assertEqual(len(options), 3)
        key = parse_results.remember((info, options))
        self.addCleanup(parse_results.release_result, key)
        with patch.object(self.media, '_connection', connection):
            for opt in options:
                url = self.media.verify(info, opt)
                name = names[int(opt.format)]
                self.assertTrue(url.endswith('/' + name))
                self.assertEqual(b.direct_media_url(key, parse_results._choice(opt)), url)
                self.assertEqual(fetch('/' + url.rsplit('/', 1)[1]), (folder / name).read_bytes())
            for opt in options:
                chosen = fmts[int(opt.format)]
                url = chosen['url']
                chosen['url'] = 'https://media.example.org/header.' + chosen['ext']
                with self.subTest(kind=chosen['ext']):
                    self.assertFalse(self.media.verify(info, opt))
                chosen['url'] = url
            for ext, names_to_try in [('mp3', ['song.mp3', 'tag.mp3']), ('webm', ['both.webm', 'init.webm', 'silent.webm'])]:
                audio = ext == 'mp3'
                opt = core.QualityOption('test', 'test', 'id', 'audio' if audio else 'video', streams=[('id', 0)])
                for j, name in enumerate(names_to_try):
                    f = dict(self.fmt, url='https://media.example.org/' + name, ext=ext,
                             vcodec='none' if audio else 'vp8', acodec='mp3' if audio else 'opus')
                    with self.subTest(file=name):
                        url = self.media.verify({'formats': [f]}, opt)
                        self.assertEqual(url, '' if j else f['url'])
                        if url:
                            self.assertEqual(fetch('/' + name), (folder / name).read_bytes())
            self.assertFalse(b.direct_media_url('missing', parse_results._choice(options[0])))
            self.assertFalse(b.direct_media_url(key, 'stale'))
            self.assertTrue(all(not h.intersection({'cookie', 'referer', 'authorization', 'origin'}) for h in headers))
            opt = options[0]
            picked = fmts[int(opt.format)]
            picked.pop('acodec')
            self.assertTrue(self.media.verify(info, opt))
            picked['url'] = 'https://media.example.org/silent.mp4'
            self.assertFalse(self.media.verify(info, opt))
            for status in (401, 403, 404, 410, 500, 302, 600):
                self.assertFalse(self.media.verify(info, opt))
            with patch.object(self.media, '_connection', side_effect=TimeoutError):
                self.assertFalse(self.media.verify(info, opt))
