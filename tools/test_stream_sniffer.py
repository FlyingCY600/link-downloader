"""Comprehensive tests for app/stream_sniffer (models, rules, ManifestServer, JS probes, CDP engine)."""
import ast
import http.server
import importlib.util
import json
import os
import py_compile
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
sys.path.insert(0, TOOLS)

from testkit import sandbox  # noqa: E402

sandbox()

from app.stream_sniffer.engine import StreamSnifferEngine, _extract_proxy_param_urls  # noqa: E402
from app.stream_sniffer.manifest_server import ManifestServer  # noqa: E402
from app.stream_sniffer.models import (  # noqa: E402
    DiscoveryConfig,
    ExtractionRule,
    InlineManifest,
    MediaCandidate,
)
from app.stream_sniffer.probes import BASE_PROBE_JS, DEEP_PROBE_JS, PICKER_JS  # noqa: E402
from app.stream_sniffer.rules import (  # noqa: E402
    builtin_kind,
    canonicalize_url,
    detect_resource,
    extract_address,
    extract_resource,
    host_matches,
    is_heuristic_namespace_candidate,
    load_config,
    save_config,
    validate_discovery,
    validate_extraction,
)
from app.stream_sniffer.verifier import sanitize_headers, verify_candidate  # noqa: E402


class ModelsTest(unittest.TestCase):
    def test_merge_priority_and_stable_id(self):
        a = MediaCandidate(
            id='https://cdn.example.com/v.mp4',
            url='https://cdn.example.com/v.mp4',
            canonical_url='https://cdn.example.com/v.mp4',
            kind='video',
            label='视频',
            mime='video/unknown',
            size=5000,
            size_source='content-length',
        )
        b = MediaCandidate(
            id=a.id,
            url=a.url,
            canonical_url=a.canonical_url,
            kind='video',
            label='MP4',
            mime='video/mp4',
            size=1024000,
            size_source='content-range',
            headers={'Referer': 'https://example.com/'},
            poster='https://cdn.example.com/poster.jpg',
            duration=125.0,
            pinned=True,
        )
        a.merge_from(b)
        self.assertEqual(a.mime, 'video/mp4')
        self.assertEqual(a.size, 1024000)
        self.assertEqual(a.size_source, 'content-range')
        self.assertEqual(a.headers.get('Referer'), 'https://example.com/')
        self.assertEqual(a.poster, 'https://cdn.example.com/poster.jpg')
        self.assertEqual(a.duration, 125.0)
        self.assertTrue(a.pinned)
        self.assertEqual(a.label, 'MP4')
        self.assertTrue(a.stable_id().startswith('ss_'))

    def test_inline_manifest_digest_dedup(self):
        m1 = InlineManifest(format='hls', text='#EXTM3U\n#EXTINF:5,\nhttps://a.com/1.ts', base_url='https://a.com/')
        m2 = InlineManifest(format='hls', text='#EXTM3U\n#EXTINF:5,\nhttps://a.com/1.ts', base_url='https://a.com/')
        m3 = InlineManifest(format='hls', text='#EXTM3U\n#EXTINF:6,\nhttps://a.com/2.ts', base_url='https://a.com/')
        self.assertEqual(m1.digest(), m2.digest())
        self.assertNotEqual(m1.digest(), m3.digest())


class RulesTest(unittest.TestCase):
    def test_host_matches_and_namespace_filter(self):
        self.assertTrue(host_matches('https://sub.cdn.example.com/a.mp4', '*.example.com'))
        self.assertTrue(host_matches('https://example.com/a.mp4', '*.example.com'))
        self.assertFalse(host_matches('https://notexample.com/a.mp4', '*.example.com'))
        self.assertTrue(is_heuristic_namespace_candidate('https://app.test/com.foo.bar.baz.qux.ts', source='inline-script'))
        self.assertFalse(is_heuristic_namespace_candidate('https://app.test/com.foo.bar.baz.qux.ts', source='network'))
        self.assertEqual(builtin_kind('https://a.com/master.m3u8?token=1'), 'hls')
        self.assertEqual(builtin_kind('https://a.com/manifest.mpd'), 'dash')

    def test_discovery_exclude_before_include_and_explain(self):
        cfg = validate_discovery({
            'version': 1,
            'siteMode': 'exclude',
            'sites': ['blocked.example.com'],
            'detectImages': False,
            'rules': [
                {
                    'id': 'inc1',
                    'name': 'Include MP4',
                    'enabled': True,
                    'action': 'include',
                    'field': 'extension',
                    'pattern': 'mp4',
                    'flags': 'i',
                    'kind': 'video',
                    'sites': [],
                },
                {
                    'id': 'exc1',
                    'name': 'Exclude Preview',
                    'enabled': True,
                    'action': 'exclude',
                    'field': 'url',
                    'pattern': 'preview',
                    'flags': 'i',
                    'kind': 'video',
                    'sites': [],
                },
            ],
        })
        res = detect_resource(
            {'url': 'https://ok.com/preview_720.mp4', 'page_url': 'https://ok.com/watch'},
            cfg,
            explain=True,
        )
        self.assertIsNone(res.kind)
        self.assertIn('排除', res.reason)
        self.assertEqual(len(res.steps), 2)

        blocked = detect_resource({'url': 'https://cdn.com/v.mp4', 'page_url': 'https://blocked.example.com/'}, cfg)
        self.assertIsNone(blocked.kind)

        img = detect_resource({'url': 'https://ok.com/pic.png', 'mime': 'image/png'}, cfg)
        self.assertIsNone(img.kind)
        cfg.detect_images = True
        img2 = detect_resource({'url': 'https://ok.com/pic.png', 'mime': 'image/png'}, cfg)
        self.assertEqual(img2.kind, 'image')

    def test_extraction_and_config_roundtrip(self):
        cfg = validate_extraction({
            'version': 1,
            'rules': [
                {
                    'id': 'x1',
                    'name': 'Extract Query URL',
                    'enabled': True,
                    'sites': [],
                    'pattern': r'[?&]target=([^&]+)',
                    'flags': 'i',
                    'output': '$1',
                    'decode': True,
                    'kind': 'hls',
                }
            ],
        })
        got = extract_address(cfg.rules[0], 'https://player.test/go?target=https%3A%2F%2Fcdn.test%2Fplay.m3u8')
        self.assertEqual(got, 'https://cdn.test/play.m3u8')

        bad_rule = ExtractionRule(id='bad', name='Bad', pattern=r'play\?id=(\d+)', output='https://user:pass@evil.com/$1')
        with self.assertRaises(ValueError):
            extract_address(bad_rule, 'https://a.com/play?id=1')

        ext_res = extract_resource(
            {'url': 'https://player.test/go?target=https%3A%2F%2Fcdn.test%2Fplay.m3u8'},
            cfg,
        )
        self.assertEqual(ext_res.url, 'https://cdn.test/play.m3u8')
        self.assertEqual(ext_res.kind, 'hls')

        empty_settings = types.SimpleNamespace(extra={})
        _, _, def_prefs = load_config(empty_settings)
        self.assertTrue(def_prefs['headless'])
        self.assertTrue(def_prefs['deep_search'])
        self.assertTrue(def_prefs['auto_parse'])

        fake_settings = types.SimpleNamespace(extra={})
        disc = DiscoveryConfig(detect_images=True, sites=['example.com'])
        save_config(fake_settings, discovery=disc, extraction=cfg, prefs={'headless': True, 'deep_search': True})
        loaded_disc, loaded_ext, loaded_prefs = load_config(fake_settings)
        self.assertTrue(loaded_disc.detect_images)
        self.assertEqual(loaded_disc.sites, ['example.com'])
        self.assertEqual(len(loaded_ext.rules), 1)
        self.assertTrue(loaded_prefs['headless'])
        self.assertTrue(loaded_prefs['deep_search'])


class ManifestServerTest(unittest.TestCase):
    def test_hls_aes_key_and_dash_serving(self):
        srv = ManifestServer()
        try:
            hls_url = srv.register_manifest(
                '#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.0,\nseg0.ts\n#EXT-X-ENDLIST\n',
                'hls',
                base_url='https://media.example.com/hls/index.m3u8',
                aes_key_hex='00112233445566778899aabbccddeeff',
            )
            self.assertTrue(hls_url.startswith('http://127.0.0.1:'))
            with urllib.request.urlopen(hls_url, timeout=5) as resp:
                body = resp.read().decode('utf-8')
            self.assertIn('https://media.example.com/hls/seg0.ts', body)
            self.assertIn('#EXT-X-KEY:METHOD=AES-128,URI="http://127.0.0.1:', body)

            key_url = body.split('URI="', 1)[1].split('"', 1)[0]
            with urllib.request.urlopen(key_url, timeout=5) as kresp:
                self.assertEqual(kresp.read(), bytes.fromhex('00112233445566778899aabbccddeeff'))

            dash_url = srv.register_manifest(
                '<?xml version="1.0"?><MPD type="static"><Period></Period></MPD>',
                'dash',
                base_url='https://media.example.com/dash/stream.mpd',
            )
            with urllib.request.urlopen(dash_url, timeout=5) as dresp:
                dbody = dresp.read().decode('utf-8')
            self.assertIn('<BaseURL>https://media.example.com/dash/stream.mpd</BaseURL>', dbody)

            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f'http://127.0.0.1:{srv.port}/m/nonexistent.m3u8', timeout=5)
            self.assertEqual(ctx.exception.code, 404)
        finally:
            srv.shutdown()


class JsProbesTest(unittest.TestCase):
    def setUp(self):
        if not shutil.which('node'):
            self.skipTest('Node.js not installed')

    def test_js_syntax_and_runtime_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            for idx, src in enumerate((BASE_PROBE_JS, DEEP_PROBE_JS, PICKER_JS)):
                p = os.path.join(tmp, f'probe_{idx}.js')
                with open(p, 'w', encoding='utf-8') as f:
                    f.write(src)
                res = subprocess.run(['node', '--check', p], capture_output=True, text=True, timeout=15)
                self.assertEqual(res.returncode, 0, res.stderr)

            harness = r"""
const fs = require('fs');
const vm = require('vm');
const sent = [];
const ctx = {
  console,
  TextEncoder,
  TextDecoder,
  URL,
  setTimeout,
  clearTimeout,
  atob: b64 => Buffer.from(b64, 'base64').toString('binary'),
  performance: { getEntriesByType: () => [{ name: 'https://cdn.test/preloaded.mp4', startTime: 10 }] },
  location: { href: 'https://page.test/watch?v=1' },
  document: {
    readyState: 'complete',
    title: 'Demo Video',
    baseURI: 'https://page.test/watch?v=1',
    documentElement: null,
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener: () => {}
  },
  MutationObserver: class { observe() {} disconnect() {} },
  Blob: class FakeBlob {
    constructor(parts, opts) { this._text = parts.join(''); this.type = opts?.type || ''; this.size = Buffer.byteLength(this._text); }
    text() { return Promise.resolve(this._text); }
  },
  fetch: async () => ({
    url: 'https://api.test/playlist',
    headers: { get: k => k.toLowerCase() === 'content-type' ? 'application/vnd.apple.mpegurl' : null },
    body: null,
    clone() {
      return {
        headers: { get: k => k.toLowerCase() === 'content-length' ? '64' : null },
        text: async () => '#EXTM3U\n#EXTINF:5.0,\nseg1.ts\n#EXT-X-ENDLIST'
      };
    }
  }),
  __ldStreamFirefly: s => sent.push(JSON.parse(s))
};
ctx.window = ctx;
ctx.URL.createObjectURL = () => 'blob:https://page.test/fake-blob-id';
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), ctx);
vm.runInContext(fs.readFileSync(process.argv[3], 'utf8'), ctx);

vm.runInContext(`(async () => {
  await fetch('https://api.test/playlist', { method: 'POST' });
  const blob = new Blob(['#EXTM3U\\n#EXTINF:4.0,\\nchunk0.ts\\n#EXT-X-ENDLIST'], { type: 'application/x-mpegURL' });
  URL.createObjectURL(blob);
  const assembled = ['#EXTM3U', '#EXTINF:3.0,', 'https://mem.test/part.ts', '#EXT-X-ENDLIST'].join('\\n');
  if (!assembled.includes('#EXTM3U')) throw new Error('join broken');
  JSON.parse('{"k":"0123456789abcdef0123456789abcdef","u":"https://json.test/video.mp4"}');
  await new Promise(r => setTimeout(r, 80));
  __ldFireflyDeepProbe.dispose();
  console.log(JSON.stringify(sent));
})()`, Object.assign(ctx, { sent }));
"""
            harness_path = os.path.join(tmp, 'harness.js')
            with open(harness_path, 'w', encoding='utf-8') as f:
                f.write(harness)
            run = subprocess.run(
                ['node', harness_path, os.path.join(tmp, 'probe_0.js'), os.path.join(tmp, 'probe_1.js')],
                capture_output=True,
                text=True,
                encoding='utf-8',
                timeout=20,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            events = json.loads(run.stdout)
            sources = {e['candidate']['source'] for e in events if e.get('type') == 'media'}
            urls = {e['candidate']['url'] for e in events if e.get('type') == 'media'}
            keys = {e['hex'] for e in events if e.get('type') == 'key'}
            self.assertIn('timing', sources)
            self.assertIn('fetch-body', sources)
            self.assertIn('blob-manifest', sources)
            self.assertIn('array-join', sources)
            self.assertIn('json-parse', sources)
            self.assertIn('https://cdn.test/preloaded.mp4', urls)
            self.assertIn('https://json.test/video.mp4', urls)
            self.assertIn('0123456789abcdef0123456789abcdef', keys)


class EngineCdpSimulationTest(unittest.TestCase):
    def test_cdp_events_hls_folding_segments_and_picker(self):
        eng = StreamSnifferEngine()
        eng.running = True
        eng.current_url = 'https://video.example.com/watch/1'

        # 1. Request & response for master HLS + sub-playlist folding
        eng.feed_cdp_event('Network.requestWillBeSent', {
            'requestId': 'r1',
            'documentURL': 'https://video.example.com/watch/1',
            'request': {'url': 'https://cdn.example.com/master.m3u8', 'method': 'GET', 'headers': {'Referer': 'https://video.example.com/'}},
        })
        eng.feed_cdp_event('Network.responseReceived', {
            'requestId': 'r1',
            'type': 'XHR',
            'response': {'url': 'https://cdn.example.com/master.m3u8', 'status': 200, 'mimeType': 'application/vnd.apple.mpegurl', 'headers': {}},
        })
        eng._apply_playlist_body(
            canonicalize_url('https://cdn.example.com/master.m3u8'),
            'hls',
            '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720\n720p/index.m3u8\n',
        )
        # Child playlist arrives afterwards: should fold into master instead of adding duplicate
        eng.feed_cdp_event('Network.responseReceived', {
            'requestId': 'r2',
            'type': 'XHR',
            'response': {'url': 'https://cdn.example.com/720p/index.m3u8', 'status': 200, 'mimeType': 'application/vnd.apple.mpegurl', 'headers': {}},
        })
        self.assertEqual(len(eng.candidates), 1)
        master = next(iter(eng.candidates.values()))
        self.assertEqual(master.heights, [720])

        # 2. Repeating MSE segments should collapse
        for i in range(1, 6):
            eng.feed_cdp_event('Network.responseReceived', {
                'requestId': f'seg{i}',
                'type': 'XHR',
                'response': {'url': f'https://cdn.example.com/chunk_{i}.mp4', 'status': 200, 'mimeType': 'video/mp4', 'headers': {'content-length': '200000'}},
            })
        self.assertEqual(len(eng.candidates), 1)

        # 3. Binding events: inline manifest + AES key + picker
        eng.feed_cdp_event('Runtime.bindingCalled', {
            'name': '__ldStreamFirefly',
            'payload': json.dumps({
                'type': 'media',
                'candidate': {
                    'url': 'blob:https://video.example.com/abc',
                    'mime': 'application/vnd.apple.mpegurl',
                    'source': 'blob-manifest',
                    'inlineManifest': {
                        'format': 'hls',
                        'text': '#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4.0,\nhttps://cdn.example.com/a.ts\n#EXT-X-ENDLIST',
                        'baseUrl': 'https://cdn.example.com/',
                    },
                },
            }),
        })
        eng.feed_cdp_event('Runtime.bindingCalled', {
            'name': '__ldStreamFirefly',
            'payload': json.dumps({'type': 'key', 'hex': 'ffeeddccbbaa99887766554433221100', 'foundBy': 'json-parse'}),
        })
        eng.feed_cdp_event('Runtime.bindingCalled', {
            'name': '__ldStreamFirefly',
            'payload': json.dumps({'type': 'pick', 'pick': {'kind': 'video', 'urls': ['https://cdn.example.com/master.m3u8'], 'duration': 60}}),
        })
        self.assertTrue(master.pinned)
        self.assertEqual(len(eng.aes_keys), 1)
        self.assertEqual(len(eng.candidates), 2)


class HygieneTest(unittest.TestCase):
    def test_compile_and_no_pyside_in_core_and_utf8_open(self):
        pkg_dir = os.path.join(ROOT, 'app', 'stream_sniffer')
        for fn in os.listdir(pkg_dir):
            if not fn.endswith('.py'):
                continue
            path = os.path.join(pkg_dir, fn)
            py_compile.compile(path, doraise=True)
            with open(path, encoding='utf-8') as f:
                src = f.read()
            tree = ast.parse(src, filename=path)
            if fn != 'ui_studio.py':
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            self.assertFalse(alias.name.startswith('PySide6'), f'{fn} imports PySide6')
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        self.assertFalse(node.module.startswith('PySide6'), f'{fn} imports PySide6')
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'open':
                    has_enc = any(k.arg == 'encoding' for k in node.keywords)
                    self.assertTrue(has_enc, f'{fn}:{node.lineno} open() missing encoding=')

        for rel in ('app/gui.py', 'app/sidebar.py', 'app/results_page.py'):
            py_compile.compile(os.path.join(ROOT, rel), doraise=True)


class StudioUiSmokeTest(unittest.TestCase):
    """Real PySide6 offscreen smoke test for MainWindow + Sniffer Studio page."""

    def test_sniffer_studio_ui_workflow(self):
        if importlib.util.find_spec('PySide6') is None:
            self.skipTest('PySide6 not installed')

        tools_dir = os.path.dirname(os.path.abspath(__file__))
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        import guikit as kit

        win = kit.start()
        try:
            win.open_stream_sniffer('https://video.example.com/watch?v=1')
            self.assertEqual(win.page, 'sniffer')
            self.assertEqual(win._ss.url_edit.text(), 'https://video.example.com/watch?v=1')

            eng = win._ss_ensure_engine()
            eng.running = True
            eng.current_url = 'https://video.example.com/watch?v=1'
            eng.feed_cdp_event('Network.requestWillBeSent', {
                'requestId': 'ui1',
                'documentURL': 'https://video.example.com/watch?v=1',
                'request': {'url': 'https://cdn.example.com/live/master.m3u8', 'method': 'GET', 'headers': {'Referer': 'https://video.example.com/'}},
            })
            eng.feed_cdp_event('Network.responseReceived', {
                'requestId': 'ui1',
                'type': 'XHR',
                'response': {'url': 'https://cdn.example.com/live/master.m3u8', 'status': 200, 'mimeType': 'application/vnd.apple.mpegurl', 'headers': {}},
            })
            eng.feed_cdp_event('Runtime.bindingCalled', {
                'name': '__ldStreamFirefly',
                'payload': json.dumps({'type': 'key', 'hex': '00112233445566778899aabbccddeeff', 'foundBy': 'json-parse'}),
            })
            kit.spin(least=30)
            win._ss_refresh()

            self.assertEqual(win._ss.list_layout.count(), 1)
            self.assertTrue(win._ss.key_card.isVisible())
            self.assertFalse(win._ss.empty_card.isVisible())

            # Toggle filters, search, images, details, select-all
            win._ss_set_type_filter('video')
            self.assertEqual(win._ss.list_layout.count(), 1)
            win._ss_set_type_filter('audio')
            self.assertEqual(win._ss.list_layout.count(), 0)
            win._ss_set_type_filter('all')
            win._ss_toggle_images(True)
            self.assertTrue(win._ss.discovery.detect_images)
            win._ss_toggle_expand(next(iter(eng.candidates)))
            win._ss_toggle_select_all()
            self.assertTrue(win._ss.batch_dl_btn.isEnabled())
            eng.running = False
            win._stream_sniffer_shutdown()
        finally:
            kit.TROUBLE.clear()

    def test_stream_sniff_auto_to_result_cards(self):
        if importlib.util.find_spec('PySide6') is None:
            self.skipTest('PySide6 not installed')

        from unittest import mock
        tools_dir = os.path.dirname(os.path.abspath(__file__))
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        import guikit as kit
        from app import browser, page_sniff
        import app.stream_sniffer.ui_studio as ui_studio

        win = kit.start()
        try:
            win._clear_results()
            cand = MediaCandidate(
                id='https://cdn.example.com/auto/video.m3u8',
                url='https://cdn.example.com/auto/video.m3u8',
                canonical_url='https://cdn.example.com/auto/video.m3u8',
                kind='hls',
                label='HLS',
                heights=[1080, 720],
                duration=120.0,
                page_url='https://page.example.com/watch/1',
                page_title='自动嗅探测试视频',
                headers={'Referer': 'https://page.example.com/'},
            )
            with (
                mock.patch.object(page_sniff, 'sniff_static', return_value=('', [])),
                mock.patch.object(browser, 'available', return_value=True),
                mock.patch.object(
                    ui_studio,
                    'sniff_headless_once',
                    return_value=('自动嗅探测试视频', [cand], {cand.id: []}, {}, [], False),
                ),
            ):
                win.stream_sniff_auto('https://page.example.com/watch/1')
                kit.spin(lambda: bool(win.rows) and not win._ss.auto_cards, why='自动生成解析卡片')

            self.assertEqual(len(win._ss.auto_cards), 0)
            self.assertEqual(len(win.rows), 1)
            row = next(iter(win.rows.values()))
            self.assertEqual(row.url, 'https://cdn.example.com/auto/video.m3u8')
            self.assertEqual(row.extra.get('title'), '自动嗅探测试视频')
            self.assertEqual(row.extra.get('headers'), {'Referer': 'https://page.example.com/'})
            self.assertFalse(row.auto_download)
        finally:
            kit.TROUBLE.clear()

    def test_stream_sniff_auto_zero_error_cards(self):
        if importlib.util.find_spec('PySide6') is None:
            self.skipTest('PySide6 not installed')

        from unittest import mock
        tools_dir = os.path.dirname(os.path.abspath(__file__))
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        import guikit as kit
        from app import browser, explain, page_sniff
        import app.stream_sniffer.ui_studio as ui_studio

        win = kit.start()
        try:
            win._clear_results()
            with (
                mock.patch.object(page_sniff, 'sniff_static', return_value=('', [])),
                mock.patch.object(browser, 'available', return_value=True),
                mock.patch.object(
                    ui_studio,
                    'sniff_headless_once',
                    return_value=('空页面', [], {}, {}, [], False),
                ),
            ):
                done = {'flag': False}
                orig_remove = win._ss_remove_auto_card

                def tracked_remove(c):
                    orig_remove(c)
                    done['flag'] = True

                with mock.patch.object(win, '_ss_remove_auto_card', side_effect=tracked_remove):
                    win.stream_sniff_auto('https://page.example.com/empty')
                    kit.spin(lambda: done['flag'], why='零结果不留卡片')

            self.assertEqual(len(win._ss.auto_cards), 0)
            self.assertEqual(len(win.rows), 0)

            # Auto-enqueued candidate whose yt-dlp parse fails must be silently removed without error card
            cand = MediaCandidate(
                id='https://cdn.example.com/dead/video.m3u8',
                url='https://cdn.example.com/dead/video.m3u8',
                canonical_url='https://cdn.example.com/dead/video.m3u8',
                kind='hls',
                label='HLS',
                page_url='https://page.example.com/watch/dead',
                page_title='失效候选',
            )
            with mock.patch.object(win, '_start_parse', lambda _tok: None):
                tok = win._ss_enqueue_to_parse(cand, auto=False, track_auto=True)
            self.assertIsNotNone(tok)
            self.assertIn(tok, win.rows)
            win._on_parse_failed(tok, explain.Why(head='HTTP 404', body='Not Found', act=explain.NONE), '404')
            self.assertNotIn(tok, win.rows)
            self.assertEqual(len(win.rows), 0)
        finally:
            kit.TROUBLE.clear()


class VerifierTest(unittest.TestCase):
    def test_sanitize_headers_strips_headless_marker(self):
        hdrs = sanitize_headers({
            'User-Agent': 'Mozilla/5.0 HeadlessChrome/131.0.0.0 Safari/537.36',
            'Referer': 'https://keke1.my/play/16.html',
            'Host': 'ignored.example.com',
        })
        self.assertNotIn('HeadlessChrome', hdrs['User-Agent'])
        self.assertIn('Chrome/131.0.0.0', hdrs['User-Agent'])
        self.assertEqual(hdrs['Referer'], 'https://keke1.my/play/16.html')
        self.assertNotIn('Host', hdrs)

    def test_local_http_stream_verification_cases(self):
        class StubHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002, ARG002
                return

            def do_GET(self):  # noqa: N802
                if self.path == '/live/master.m3u8':
                    body = b'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=1280x720\n720p.m3u8\n'
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/vnd.apple.mpegurl')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == '/live/720p.m3u8':
                    body = b'#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4.0,\nseg0.ts\n#EXT-X-ENDLIST\n'
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/vnd.apple.mpegurl')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == '/live/seg0.ts':
                    body = (b'\x47\x40\x11\x10' + b'\xff' * 184) * 2
                    self.send_response(206)
                    self.send_header('Content-Type', 'video/mp2t')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == '/dead404/master.m3u8':
                    body = b'#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4.0,\nseg0.ts\n#EXT-X-ENDLIST\n'
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/vnd.apple.mpegurl')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == '/dead404/seg0.ts':
                    body = b'404 Not Found'
                    self.send_response(404)
                    self.send_header('Content-Type', 'text/plain')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == '/htmlerr/master.m3u8':
                    body = b'#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4.0,\nseg0.ts\n#EXT-X-ENDLIST\n'
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/vnd.apple.mpegurl')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == '/htmlerr/seg0.ts':
                    body = b'<!DOCTYPE html><html><body>404 Not Found</body></html>'
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/html')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == '/noref/video.mp4':
                    if self.headers.get('Referer'):
                        self.send_response(403)
                        self.send_header('Content-Length', '0')
                        self.end_headers()
                        return
                    body = b'\x00\x00\x00\x18ftypmp42' + b'\x00' * 128
                    self.send_response(206)
                    self.send_header('Content-Type', 'video/mp4')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.send_header('Content-Length', '0')
                self.end_headers()

        class Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True

        srv = Srv(('127.0.0.1', 0), StubHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        base = f'http://127.0.0.1:{srv.server_address[1]}'
        try:
            ok_hls = verify_candidate(MediaCandidate(
                id=f'{base}/live/master.m3u8',
                url=f'{base}/live/master.m3u8',
                canonical_url=f'{base}/live/master.m3u8',
                kind='hls',
                label='HLS',
            ))
            self.assertTrue(ok_hls.ok, repr(ok_hls))
            self.assertEqual(ok_hls.heights, [720])

            dead_hls = verify_candidate(MediaCandidate(
                id=f'{base}/dead404/master.m3u8',
                url=f'{base}/dead404/master.m3u8',
                canonical_url=f'{base}/dead404/master.m3u8',
                kind='hls',
                label='HLS',
            ))
            self.assertFalse(dead_hls.ok, repr(dead_hls))

            html_hls = verify_candidate(MediaCandidate(
                id=f'{base}/htmlerr/master.m3u8',
                url=f'{base}/htmlerr/master.m3u8',
                canonical_url=f'{base}/htmlerr/master.m3u8',
                kind='hls',
                label='HLS',
            ))
            self.assertFalse(html_hls.ok, repr(html_hls))

            noref_mp4 = verify_candidate(MediaCandidate(
                id=f'{base}/noref/video.mp4',
                url=f'{base}/noref/video.mp4',
                canonical_url=f'{base}/noref/video.mp4',
                kind='video',
                label='MP4',
                headers={'Referer': 'https://blocked.example.com/', 'Origin': 'https://blocked.example.com'},
            ))
            self.assertTrue(noref_mp4.ok, repr(noref_mp4))
            self.assertNotIn('Referer', noref_mp4.resolved_headers)
            self.assertNotIn('Origin', noref_mp4.resolved_headers)

            fallback_hls = verify_candidate(
                MediaCandidate(
                    id=f'{base}/live/expired.m3u8',
                    url=f'{base}/live/expired.m3u8',
                    canonical_url=f'{base}/live/expired.m3u8',
                    kind='hls',
                    label='HLS',
                ),
                manifest_text=f'#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4.0,\n{base}/live/seg0.ts\n#EXT-X-ENDLIST\n',
            )
            self.assertTrue(fallback_hls.ok, repr(fallback_hls))
            self.assertTrue(fallback_hls.use_local_manifest)
        finally:
            srv.shutdown()
            srv.server_close()


class ProxyAndTrimTest(unittest.TestCase):
    def test_proxy_param_decode_and_active_protection(self):
        proxy_url = (
            'https://keke1.my/api/web_m3u8_proxy.php'
            '?url=aHR0cHM6Ly9zdmlwLnJ5aXBsYXkxOC5jb20vMjAyNjEwMDkvMTI2NTRfNTY0Yjc0MWUvaW5kZXgubTN1OA==&probe=1&ticket=abc'
        )
        decoded = _extract_proxy_param_urls(proxy_url)
        self.assertEqual(decoded, ['https://svip.ryiplay18.com/20261009/12654_564b741e/index.m3u8'])

        # First observed via passive fetch-body catalog scan, later actively via proxy-param:
        eng = StreamSnifferEngine()
        eng.running = True
        eng.current_url = 'https://keke1.my/play/16.html'
        eng._ingest_candidate({
            'url': 'https://svip.ryiplay18.com/20261009/12654_564b741e/index.m3u8',
            'mime': 'application/vnd.apple.mpegurl',
            'source': 'fetch-body',
        })
        target_id = canonicalize_url('https://svip.ryiplay18.com/20261009/12654_564b741e/index.m3u8')
        self.assertEqual(eng.candidates[target_id].source, 'fetch-body')

        eng.feed_cdp_event('Network.requestWillBeSent', {
            'requestId': 'prx1',
            'documentURL': 'https://keke1.my/play/16.html',
            'request': {
                'url': proxy_url,
                'method': 'GET',
                'headers': {'Referer': 'https://keke1.my/play/16.html', 'Origin': 'https://keke1.my'},
            },
        })
        self.assertIn(target_id, eng.candidates)
        cand = eng.candidates[target_id]
        self.assertEqual(cand.source, 'proxy-param')
        self.assertEqual(cand.headers, {})

        # Flood with 350 passive fetch-json / fetch-body entries: active proxy-param must NOT be evicted
        for i in range(350):
            eng._ingest_candidate({
                'url': f'https://noise{i}.example.com/v.m3u8',
                'mime': 'application/vnd.apple.mpegurl',
                'source': 'fetch-body' if i % 2 else 'fetch-json',
            })
        self.assertLessEqual(len(eng.candidates), 300)
        self.assertIn(target_id, eng.candidates)


def load_tests(loader, _standard_tests, _pattern):
    """Run StudioUiSmokeTest last because guikit.start() patches socket/curl_cffi process-wide."""
    suite = unittest.TestSuite()
    ordered = (
        ModelsTest,
        RulesTest,
        ManifestServerTest,
        VerifierTest,
        JsProbesTest,
        EngineCdpSimulationTest,
        ProxyAndTrimTest,
        HygieneTest,
        StudioUiSmokeTest,
    )
    for cls in ordered:
        suite.addTests(loader.loadTestsFromTestCase(cls))
    return suite


if __name__ == '__main__':
    unittest.main(verbosity=2)
