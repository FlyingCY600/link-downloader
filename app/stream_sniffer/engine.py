"""CDP-based web media sniffer engine adapted from StreamFirefly."""
from __future__ import annotations

import base64
import json
import re
import threading
import time
from urllib.parse import parse_qs, unquote, urlparse

from .. import browser, sniffer
from .models import AesKeyCandidate, DiscoveryConfig, ExtractionConfig, InlineManifest, MediaCandidate
from .probes import BASE_PROBE_JS, DEEP_PROBE_JS, PICKER_JS
from .rules import (
    canonicalize_url,
    detect_resource,
    extract_resource,
    is_heuristic_namespace_candidate,
    label_for,
)
from .verifier import VerifiedStream, sanitize_headers, verify_candidates

_BUCKET_LIMITS = {'core': 300, 'image': 200}
_AES_128_RE = re.compile(r'METHOD=AES-128\b', re.I)
_UA_HEADLESS_RE = re.compile(r'HeadlessChrome/', re.I)
_CHROME_FALLBACK_UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
)
ACTIVE_SOURCES = frozenset({
    'network',
    'proxy-param',
    'blob-manifest',
    'dom',
    'timing',
    'worker-generated-hls',
    'pick',
})


def _decode_proxy_value(val: str) -> str:
    s = unquote((val or '').strip())
    if s.startswith(('http://', 'https://')) and not any(ch.isspace() for ch in s):
        return s
    compact = re.sub(r'\s+', '', s)
    if len(compact) < 12 or not re.fullmatch(r'[A-Za-z0-9+/_=-]+', compact):
        return ''
    padded = compact + '=' * (-len(compact) % 4)
    for fn in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            text = fn(padded).decode('utf-8', 'strict').strip()
        except Exception:  # noqa: BLE001
            continue
        if text.startswith(('http%3A', 'https%3A', 'http%3a', 'https%3a')):
            text = unquote(text)
        if text.startswith(('http://', 'https://')) and not any(ch.isspace() for ch in text):
            return text
    return ''


def _extract_proxy_param_urls(url: str) -> list[str]:
    """Extract literal or base64-encoded http(s) URLs embedded in proxy/probe query parameters."""
    if not url or not url.startswith(('http://', 'https://')):
        return []
    query = urlparse(url).query
    if not query or '=' not in query:
        return []
    orig_canon = canonicalize_url(url)
    out: list[str] = []
    seen: set[str] = set()
    for values in parse_qs(query, keep_blank_values=False).values():
        for val in values:
            decoded = _decode_proxy_value(val)
            if not decoded:
                continue
            canon = canonicalize_url(decoded)
            if canon == orig_canon or canon in seen:
                continue
            seen.add(canon)
            out.append(decoded)
    return out


def _browser_for(url: str) -> str:
    from .. import site_login
    return site_login.browser_for(url)


def _parse_content_range_total(value: str) -> int:
    m = re.search(r'/(\d+)\s*$', value or '')
    return int(m.group(1)) if m else 0


class StreamSnifferEngine:
    """Interactive & headless CDP media sniffer integrating StreamFirefly probes and rules."""

    def __init__(
        self,
        discovery_config: DiscoveryConfig | None = None,
        extraction_config: ExtractionConfig | None = None,
        on_change=None,
        on_status=None,
        on_pick=None,
    ):
        self.discovery_config = discovery_config or DiscoveryConfig()
        self.extraction_config = extraction_config or ExtractionConfig()
        self.on_change = on_change or (lambda: None)
        self.on_status = on_status or (lambda _state, _msg='': None)
        self.on_pick = on_pick or (lambda _pick: None)

        self.candidates: dict[str, MediaCandidate] = {}
        self.aes_keys: list[AesKeyCandidate] = []
        self.manifest_texts: dict[str, str] = {}
        self.title = ''
        self.current_url = ''
        self.running = False
        self.paused = False
        self.headless = False
        self.deep_search = False
        self.picking = False
        self.drm = False
        self.error = ''

        self._lock = threading.RLock()
        self._b = None
        self._own = None
        self._session = None
        self._handlers = []
        self._root: dict[str, str] = {}
        self._page_url: dict[str, str] = {}
        self._deep_doc_scripts: dict[str, str] = {}
        self._reqs: dict[tuple[str, str], dict] = {}
        self._recent_url_ctx: dict[str, dict] = {}
        self._pending_playlists: dict[tuple[str, str], tuple[str, str]] = {}
        self._variant_of: dict[str, str] = {}
        self._templates: dict[str, int] = {}
        self._segments: set[str] = set()
        self._raw_items: dict[str, dict] = {}
        self._seen_keys: set[str] = set()
        self._seen_proxy_urls: set[str] = set()
        self._ua_override: str = ''

    # ------------------------------------------------------------------ Lifecycle
    def start(self, url: str, *, headless: bool = False, deep_search: bool = False) -> None:
        """Launch or attach browser, install StreamFirefly probes, and navigate to url."""
        with self._lock:
            self.clear()
            self.current_url = url
            self.headless = bool(headless)
            self.deep_search = bool(deep_search)
            self.paused = False
            self.picking = False
            self.drm = False
            self.error = ''

        name = _browser_for(url)
        if headless:
            browser.close_window()
            b = self._own = browser.Browser(headless=True, name=name)
            pages = b.pages()
            tid = pages[0]['targetId'] if pages else b.cdp.call('Target.createTarget', {'url': 'about:blank'})['targetId']
        else:
            b, tid = browser.window('about:blank', name)

        self._b = b
        cdp = b.cdp
        for event_name, fn in (
            ('Target.attachedToTarget', self._on_attached),
            ('Target.targetInfoChanged', self._on_info),
            ('Network.requestWillBeSent', self._on_request),
            ('Network.responseReceived', self._on_response),
            ('Network.loadingFinished', self._on_finished),
            ('Runtime.bindingCalled', self._on_binding),
        ):
            cdp.on(event_name, fn)
            self._handlers.append((event_name, fn))

        self.running = True
        cdp.call('Target.setDiscoverTargets', {'discover': True})
        cdp.call('Target.setAutoAttach', {'autoAttach': True, 'waitForDebuggerOnStart': False, 'flatten': True})
        self._session = cdp.call('Target.attachToTarget', {'targetId': tid, 'flatten': True})['sessionId']
        self._setup(self._session, None)
        cdp.call('Page.navigate', {'url': url}, session=self._session, timeout=30)
        self.on_status('running', '')
        threading.Thread(target=self._watch, daemon=True, name='ss-watch').start()

    def navigate(self, url: str) -> None:
        """Navigate current browser session to a new URL without restarting."""
        b, sess = self._b, self._session
        if b is None or not b.alive or not sess:
            raise browser.BrowserError('浏览器会话未启动')
        with self._lock:
            self.current_url = url
            self.title = ''
            self.drm = False
            self.picking = False
        b.cdp.call('Page.navigate', {'url': url}, session=sess, timeout=30)
        self.on_change()

    def stop(self, close_browser: bool = True) -> bool:
        was = self.running
        self.running = False
        self.picking = False
        b = self._b
        if b is not None:
            try:
                if b.alive:
                    self._eval_all('window.__ldFireflyPicker?.stop?.();')
            except Exception:  # noqa: BLE001
                pass
            for event_name, fn in self._handlers:
                b.cdp.off(event_name, fn)
        self._handlers = []
        self._b = None
        self._session = None
        if self._own is not None:
            own, self._own = self._own, None
            own.close(wait=3)
        elif close_browser and b is not None and browser.current_window() is b:
            browser.close_window()
        if was:
            self.on_status('stopped', '')
        return was

    def clear(self) -> None:
        with self._lock:
            self.candidates.clear()
            self.aes_keys.clear()
            self.manifest_texts.clear()
            self._reqs.clear()
            self._recent_url_ctx.clear()
            self._pending_playlists.clear()
            self._variant_of.clear()
            self._templates.clear()
            self._segments.clear()
            self._raw_items.clear()
            self._seen_keys.clear()
            self._seen_proxy_urls.clear()
            self.drm = False
        self.on_change()

    def snapshot(self) -> tuple[list[MediaCandidate], list[AesKeyCandidate], str]:
        """Thread-safe snapshot of (candidates, aes_keys, title) for UI rendering."""
        with self._lock:
            return list(self.candidates.values()), list(self.aes_keys), self.title

    def _setup(self, session: str, parent: str | None) -> None:
        with self._lock:
            self._root[session] = self._root.get(parent, session) if parent else session
        b = self._b
        if b is None or not b.alive:
            return
        cdp = b.cdp
        if self.headless:
            ua = self._ua_override
            if not ua:
                try:
                    ver = cdp.call('Browser.getVersion', timeout=4)
                    raw_ua = str(ver.get('userAgent') or '')
                    ua = _UA_HEADLESS_RE.sub('Chrome/', raw_ua) if raw_ua else _CHROME_FALLBACK_UA
                except browser.BrowserError:
                    ua = _CHROME_FALLBACK_UA
                self._ua_override = ua
            try:
                cdp.call('Emulation.setUserAgentOverride', {'userAgent': ua}, session=session, timeout=4)
            except browser.BrowserError:
                pass
        for method, params in (
            ('Network.enable', {}),
            ('Page.enable', {}),
            ('Runtime.enable', {}),
            ('Target.setAutoAttach', {'autoAttach': True, 'waitForDebuggerOnStart': False, 'flatten': True}),
            ('Runtime.addBinding', {'name': '__ldStreamFirefly'}),
            ('Page.addScriptToEvaluateOnNewDocument', {'source': BASE_PROBE_JS}),
        ):
            try:
                cdp.call(method, params, session=session, timeout=8)
            except browser.BrowserError:
                pass

        if self.deep_search:
            try:
                res = cdp.call('Page.addScriptToEvaluateOnNewDocument', {'source': DEEP_PROBE_JS}, session=session, timeout=8)
                if res.get('identifier'):
                    with self._lock:
                        self._deep_doc_scripts[session] = res['identifier']
            except browser.BrowserError:
                pass

        for js in (BASE_PROBE_JS, DEEP_PROBE_JS if self.deep_search else ''):
            if not js:
                continue
            try:
                cdp.call('Runtime.evaluate', {'expression': js}, session=session, timeout=6)
            except browser.BrowserError:
                pass
        if self.paused:
            try:
                cdp.call('Runtime.evaluate', {'expression': 'window.__ldFireflyProbeApi?.setActive?.(false)'}, session=session, timeout=4)
            except browser.BrowserError:
                pass
        else:
            try:
                cdp.call('Runtime.evaluate', {'expression': 'window.__ldFireflyProbeApi?.flush?.()'}, session=session, timeout=4)
            except browser.BrowserError:
                pass

    def _watch(self) -> None:
        n = 0
        while self.running and self._b is not None and self._b.alive:
            time.sleep(0.5)
            n += 1
            if n % 2 == 0 and self.running:
                self._poll_title()
            if self.headless and not self.paused and n in (4, 8, 14, 22):
                self.autoplay()
        if self.running:
            self.running = False
            self.picking = False
            self.on_status('closed', '浏览器窗口已关闭')

    def _eval_all(self, expression: str) -> int:
        b = self._b
        if b is None or not b.alive:
            return 0
        with self._lock:
            sessions = list(self._root)
        count = 0
        for sess in sessions:
            try:
                r = b.cdp.call('Runtime.evaluate', {'expression': expression, 'returnByValue': True}, session=sess, timeout=5)
                val = (r.get('result') or {}).get('value')
                if isinstance(val, (int, float)):
                    count += int(val)
            except (browser.BrowserError, ValueError, TypeError):
                continue
        return count

    # ------------------------------------------------------------------ Interactive controls
    def set_deep_search(self, enabled: bool) -> None:
        enabled = bool(enabled)
        with self._lock:
            if self.deep_search == enabled:
                return
            self.deep_search = enabled
            sessions = list(self._root)
            doc_scripts = dict(self._deep_doc_scripts)
        b = self._b
        if b is None or not b.alive:
            return
        if enabled:
            for sess in sessions:
                try:
                    res = b.cdp.call('Page.addScriptToEvaluateOnNewDocument', {'source': DEEP_PROBE_JS}, session=sess, timeout=6)
                    if res.get('identifier'):
                        with self._lock:
                            self._deep_doc_scripts[sess] = res['identifier']
                    b.cdp.call('Runtime.evaluate', {'expression': DEEP_PROBE_JS}, session=sess, timeout=6)
                except browser.BrowserError:
                    continue
        else:
            for sess, ident in doc_scripts.items():
                try:
                    b.cdp.call('Page.removeScriptToEvaluateOnNewDocument', {'identifier': ident}, session=sess, timeout=5)
                except browser.BrowserError:
                    pass
            with self._lock:
                self._deep_doc_scripts.clear()
            self._eval_all('window.__ldFireflyDeepProbe?.dispose?.();')
        self.on_change()

    def set_paused(self, paused: bool) -> None:
        paused = bool(paused)
        with self._lock:
            self.paused = paused
        self._eval_all(f'window.__ldFireflyProbeApi?.setActive?.({"false" if paused else "true"});')
        self.on_change()

    def rescan(self, autoplay: bool = True) -> None:
        self._eval_all('window.__ldFireflyProbeApi?.rescan?.();')
        if autoplay:
            self.autoplay()

    def autoplay(self) -> int:
        return self._eval_all('window.__ldFireflyProbeApi?.autoplay?.() || 0;')

    def start_picker(self) -> None:
        if self.headless or not self.running or self._b is None or not self._b.alive:
            return
        with self._lock:
            self.picking = True
            sessions = list(self._root)
        for sess in sessions:
            try:
                self._b.cdp.call('Runtime.evaluate', {'expression': PICKER_JS + '\nwindow.__ldFireflyPicker?.start?.();'}, session=sess, timeout=5)
            except browser.BrowserError:
                continue
        self.on_change()

    def stop_picker(self) -> None:
        with self._lock:
            self.picking = False
        self._eval_all('window.__ldFireflyPicker?.stop?.();')
        self.on_change()

    def update_rules(self, discovery: DiscoveryConfig, extraction: ExtractionConfig) -> None:
        with self._lock:
            self.discovery_config = discovery
            self.extraction_config = extraction
            raw_items = list(self._raw_items.values())
            pinned_urls = {c.canonical_url for c in self.candidates.values() if c.pinned}
            focused_urls = {c.canonical_url for c in self.candidates.values() if c.focused}
            old_heights = {c.id: list(c.heights) for c in self.candidates.values() if c.heights}
            old_durations = {c.id: c.duration for c in self.candidates.values() if c.duration}
            old_live = {c.id: c.live for c in self.candidates.values() if c.live}
            old_protected = {c.id: c.protected for c in self.candidates.values() if c.protected}
            old_aes = {c.id: c.has_aes_key for c in self.candidates.values() if c.has_aes_key}
            old_codec = {c.id: c.codec for c in self.candidates.values() if c.codec}
            self.candidates.clear()
            self._templates.clear()
            self._segments.clear()
            self._variant_of.clear()

        for item in raw_items:
            self._ingest_candidate(item, reevaluating=True)

        with self._lock:
            for cid, cand in self.candidates.items():
                if cand.canonical_url in pinned_urls:
                    cand.pinned = True
                if cand.canonical_url in focused_urls:
                    cand.focused = True
                if cid in old_heights and not cand.heights:
                    cand.heights = old_heights[cid]
                if cid in old_durations and not cand.duration:
                    cand.duration = old_durations[cid]
                if old_live.get(cid):
                    cand.live = True
                if old_protected.get(cid):
                    cand.protected = True
                if old_aes.get(cid):
                    cand.has_aes_key = True
                if cid in old_codec and not cand.codec:
                    cand.codec = old_codec[cid]
        self.on_change()

    # ------------------------------------------------------------------ CDP Event handling
    def feed_cdp_event(self, method: str, params: dict, session: str = 'main') -> None:
        """Public synchronous entrypoint for testing CDP events without a live browser."""
        handlers = {
            'Target.attachedToTarget': self._on_attached,
            'Target.targetInfoChanged': self._on_info,
            'Network.requestWillBeSent': self._on_request,
            'Network.responseReceived': self._on_response,
            'Network.loadingFinished': self._on_finished,
            'Runtime.bindingCalled': self._on_binding,
        }
        fn = handlers.get(method)
        if fn is not None:
            fn(params, session)

    def _on_attached(self, params: dict, parent: str | None) -> None:
        info = params.get('targetInfo') or {}
        session = params.get('sessionId')
        if not session or info.get('type') not in ('page', 'iframe', 'worker'):
            return
        if info.get('type') == 'page':
            with self._lock:
                self._page_url[session] = info.get('url') or ''
        if self._b is not None:
            threading.Thread(target=self._setup, args=(session, parent), daemon=True, name='ss-setup').start()

    def _on_info(self, params: dict, _session: str | None) -> None:
        info = params.get('targetInfo') or {}
        if info.get('type') == 'page':
            self._set_title(info.get('title') or '', info.get('url') or '')

    def _set_title(self, title: str, url: str) -> None:
        changed = False
        with self._lock:
            if (
                url.startswith('http')
                and title
                and title != self.title
                and title not in url
                and not title.startswith(('http://', 'https://', 'about:'))
            ):
                self.title = title
                for cand in self.candidates.values():
                    if not cand.page_title:
                        cand.page_title = title
                changed = True
            if url.startswith('http') and not self.current_url:
                self.current_url = url
        if changed:
            self.on_change()

    def _poll_title(self) -> None:
        b = self._b
        if b is None:
            return
        try:
            pages = [p for p in b.pages() if (p.get('url') or '').startswith('http')]
        except browser.BrowserError:
            return
        if pages:
            self._set_title(pages[-1].get('title') or '', pages[-1].get('url') or '')

    def _on_request(self, params: dict, session: str) -> None:
        req = params.get('request') or {}
        url = req.get('url') or ''
        if not url.startswith('http'):
            return
        if req.get('method') == 'POST' and sniffer._DRM_URL.search(url) and not self.drm:
            self.drm = True
            self._mark_protected()
        headers = sanitize_headers(
            {
                k: v for k, v in (req.get('headers') or {}).items()
                if k.lower() in ('referer', 'user-agent', 'origin')
            }
        )
        ctx = {
            'url': url,
            'headers': headers,
            'referer': headers.get('Referer') or headers.get('referer') or '',
            'doc': params.get('documentURL') or '',
            'ts': time.time(),
        }
        with self._lock:
            if len(self._reqs) > 4000:
                self._reqs.clear()
            self._reqs[(session, params.get('requestId'))] = ctx
            if len(self._recent_url_ctx) > 500:
                oldest = next(iter(self._recent_url_ctx))
                self._recent_url_ctx.pop(oldest, None)
            self._recent_url_ctx[canonicalize_url(url)] = ctx
            root = self._root.get(session, session)
            page_url = ctx['doc'] or self._page_url.get(root) or self.current_url

        if not self.paused:
            self._ingest_proxy_params(url, page_url)

    def _ingest_proxy_params(self, url: str, page_url: str) -> None:
        inner_urls = _extract_proxy_param_urls(url)
        if not inner_urls:
            return
        for inner in inner_urls:
            canon = canonicalize_url(inner)
            with self._lock:
                if canon in self._seen_proxy_urls:
                    continue
                if len(self._seen_proxy_urls) > 2000:
                    self._seen_proxy_urls.clear()
                self._seen_proxy_urls.add(canon)
            self._ingest_candidate({
                'url': inner,
                'page_url': page_url,
                'page_title': self.title,
                'headers': {},
                'referer': '',
                'source': 'proxy-param',
            })

    def _on_response(self, params: dict, session: str) -> None:
        resp = params.get('response') or {}
        url = resp.get('url') or ''
        status = resp.get('status') or 0
        if not url.startswith('http') or not 200 <= status < 300:
            return
        if self.paused:
            return

        rid = (session, params.get('requestId'))
        mime = (resp.get('mimeType') or '').lower().split(';', 1)[0].strip()
        hdrs = {k.lower(): v for k, v in (resp.get('headers') or {}).items()}
        content_range = hdrs.get('content-range') or ''
        range_size = _parse_content_range_total(content_range)
        len_size = int(hdrs['content-length']) if (hdrs.get('content-length') or '').isdigit() else 0
        size = range_size or len_size
        size_source = 'content-range' if range_size else ('content-length' if len_size else '')

        with self._lock:
            req = self._reqs.get(rid) or {}
            root = self._root.get(session, session)
            page_url = req.get('doc') or self._page_url.get(root) or self.current_url

        item = {
            'url': url,
            'mime': mime,
            'size': size,
            'size_source': size_source,
            'page_url': page_url,
            'page_title': self.title,
            'headers': dict(req.get('headers') or {}),
            'referer': req.get('referer') or page_url,
            'source': 'network',
            'resource_type': str(params.get('type') or '').lower(),
        }
        cid = self._ingest_candidate(item)
        if cid:
            cand = self.candidates.get(cid)
            if cand and cand.kind in ('hls', 'dash') and not cand.inline_manifest:
                with self._lock:
                    self._pending_playlists[rid] = (cid, cand.kind)

    def _on_finished(self, params: dict, session: str) -> None:
        rid = (session, params.get('requestId'))
        with self._lock:
            item = self._pending_playlists.pop(rid, None)
        if item is not None and self._b is not None:
            threading.Thread(target=self._read_playlist, args=(rid, *item), daemon=True, name='ss-playlist').start()

    def _on_binding(self, params: dict, _session: str) -> None:
        if params.get('name') != '__ldStreamFirefly':
            return
        raw = params.get('payload') or ''
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        kind = msg.get('type')
        if kind == 'media' and not self.paused:
            cand = msg.get('candidate')
            if isinstance(cand, dict) and cand.get('url'):
                self._ingest_candidate(cand)
        elif kind == 'key':
            self._ingest_key(msg.get('hex') or '', msg.get('foundBy') or 'deep-search')
        elif kind == 'focus':
            self._ingest_focus(msg.get('focus') or {})
        elif kind == 'pick':
            self._ingest_pick(msg.get('pick') or {})
        elif kind == 'pick_cancel':
            with self._lock:
                self.picking = False
            self.on_change()

    # ------------------------------------------------------------------ Candidate ingestion
    def _ingest_key(self, hex_str: str, source: str) -> None:
        clean = (hex_str or '').strip().lower()
        if not re.fullmatch(r'[a-f0-9]{32}', clean):
            return
        with self._lock:
            if clean in self._seen_keys or len(self.aes_keys) >= 64:
                return
            self._seen_keys.add(clean)
            self.aes_keys.append(AesKeyCandidate(hex=clean, source=source, found_at=time.time()))
        self.on_change()

    def _ingest_focus(self, focus: dict) -> None:
        url = canonicalize_url(str(focus.get('url') or ''))
        if not url:
            return
        poster = str(focus.get('poster') or '')
        duration = float(focus.get('duration') or 0)
        changed = False
        with self._lock:
            for cand in self.candidates.values():
                match = cand.canonical_url == url or (duration and cand.duration and abs(cand.duration - duration) < 1.5 and cand.kind in ('hls', 'dash'))
                if cand.focused != bool(match):
                    cand.focused = bool(match)
                    changed = True
                if match and poster and not cand.poster:
                    cand.poster = poster
                    changed = True
        if changed:
            self.on_change()

    def _ingest_pick(self, pick: dict) -> None:
        urls = {canonicalize_url(u) for u in (pick.get('urls') or []) if isinstance(u, str)}
        poster = str(pick.get('poster') or '')
        duration = float(pick.get('duration') or 0)
        width = int(pick.get('width') or 0)
        height = int(pick.get('height') or 0)
        pick_kind = str(pick.get('kind') or 'video')

        with self._lock:
            self.picking = False
            matched_ids = []
            for cid, cand in self.candidates.items():
                if cand.canonical_url in urls or any(p in urls for p in cand.parents):
                    cand.pinned = True
                    if poster and not cand.poster:
                        cand.poster = poster
                    if width and not cand.width:
                        cand.width = width
                    if height and not cand.height:
                        cand.height = height
                    if duration and not cand.duration:
                        cand.duration = duration
                    matched_ids.append(cid)
                elif duration and cand.kind in ('hls', 'dash') and cand.duration and abs(cand.duration - duration) < 2.0:
                    cand.pinned = True
                    if poster and not cand.poster:
                        cand.poster = poster
                    matched_ids.append(cid)

        # If user picked a direct media tag whose URL wasn't already listed, ingest it as a pinned candidate
        if not matched_ids:
            for u in pick.get('urls') or []:
                if isinstance(u, str) and u.startswith('http'):
                    self._ingest_candidate({
                        'url': u,
                        'mime': 'image/unknown' if pick_kind == 'image' else ('audio/unknown' if pick_kind == 'audio' else 'video/unknown'),
                        'poster': poster,
                        'width': width,
                        'height': height,
                        'duration': duration,
                        'page_url': self.current_url,
                        'page_title': self.title,
                        'source': 'pick',
                        'pinned': True,
                    })
                    break
        self.on_pick(pick)
        self.on_change()

    def _ingest_candidate(self, raw: dict, *, reevaluating: bool = False) -> str | None:
        url = str(raw.get('url') or '').strip()
        if not url:
            return None
        inline_raw = raw.get('inline_manifest') or raw.get('inlineManifest')
        inline_obj = None
        if isinstance(inline_raw, InlineManifest):
            inline_obj = inline_raw
        elif isinstance(inline_raw, dict) and inline_raw.get('text'):
            inline_obj = InlineManifest(
                format=str(inline_raw.get('format') or 'hls'),
                text=str(inline_raw.get('text') or ''),
                base_url=str(inline_raw.get('baseUrl') or inline_raw.get('base_url') or url),
                source_url=str(inline_raw.get('sourceUrl') or inline_raw.get('source_url') or ''),
            )

        if not url.startswith('http') and inline_obj is None:
            return None

        source = str(raw.get('source') or 'network')
        mime = str(raw.get('mime') or '').lower().split(';', 1)[0].strip()
        resource_type = str(raw.get('resource_type') or raw.get('resourceType') or '')
        segment_kind = str(raw.get('segment_kind') or raw.get('segmentKind') or '')

        if is_heuristic_namespace_candidate(
            url, inline_manifest=inline_obj, resource_type=resource_type, mime=mime, source=source
        ):
            return None

        now = time.time()
        raw_id = inline_obj.digest() if inline_obj is not None else canonicalize_url(url)
        if not reevaluating:
            with self._lock:
                self._raw_items.setdefault(raw_id, dict(raw))

        with self._lock:
            existing = self.candidates.get(raw_id)
            fallback_kind = (existing.extraction or {}).get('kind') if existing and existing.extraction else None
            det = detect_resource(raw, self.discovery_config, fallback_kind=fallback_kind)

        kind = det.kind
        if not kind:
            return None
        if kind == 'segment':
            if segment_kind == 'key':
                self._mark_hls_aes_key(raw.get('parentUrl') or raw.get('parent_url') or '')
            return None

        u = urlparse(url)
        if not det.rule_id and sniffer.AD.search(u.path):
            return None

        if kind in ('video', 'audio') and not det.rule_id and not inline_obj and source != 'pick':
            tpl = sniffer._template(url)
            with self._lock:
                if tpl in self._segments:
                    return None
                self._templates[tpl] = self._templates.get(tpl, 0) + 1
                if self._templates[tpl] >= 4 and re.search(r'\d', u.path):
                    self._segments.add(tpl)
                    removed = [k for k, c in self.candidates.items() if c.kind in ('video', 'audio') and sniffer._template(c.url) == tpl]
                    for k in removed:
                        self.candidates.pop(k, None)
                    if removed:
                        self.on_change()
                    return None

        # Check HLS master/variant folding
        addr_key = sniffer._addr(url) if url.startswith('http') else raw_id
        parent_url = str(raw.get('parentUrl') or raw.get('parent_url') or '')
        if kind in ('hls', 'dash') and not inline_obj:
            with self._lock:
                master_id = self._variant_of.get(addr_key)
                if master_id and master_id in self.candidates:
                    master = self.candidates[master_id]
                    dur = float(raw.get('duration') or 0)
                    if dur and not master.duration:
                        master.duration = dur
                        self.on_change()
                    return master_id

        headers = dict(raw.get('headers') or {})
        referer = str(raw.get('referer') or '')
        if inline_obj is not None and not headers:
            with self._lock:
                ctx = self._recent_url_ctx.get(canonicalize_url(inline_obj.source_url or url)) or self._recent_url_ctx.get(canonicalize_url(raw.get('pageUrl') or raw.get('page_url') or ''))
            if ctx:
                headers = dict(ctx.get('headers') or {})
                referer = referer or ctx.get('referer') or ''

        page_url = str(raw.get('page_url') or raw.get('pageUrl') or self.current_url or '')
        page_title = str(raw.get('page_title') or raw.get('pageTitle') or self.title or '')
        if page_title and not self.title and not page_title.startswith(('http://', 'https://')):
            self.title = page_title

        size = int(raw.get('size') or 0)
        size_source = str(raw.get('size_source') or '')
        height = int(raw.get('height') or 0)
        heights = list(raw.get('heights') or [])
        if not heights and height:
            heights = [height]
        elif not heights and kind in ('video', 'audio'):
            qh = sniffer.quality_height(url)
            if qh:
                heights = [qh]

        duration = float(raw.get('duration') or 0)
        live = bool(raw.get('live')) or (label_for(kind, url, mime) == 'FLV' and kind == 'video' and not size)
        protected = bool(raw.get('protected')) or (self.drm and kind in ('hls', 'dash'))
        has_aes = bool(raw.get('has_aes_key'))
        if inline_obj is not None and inline_obj.format == 'hls':
            info = sniffer.parse_m3u8(inline_obj.text, inline_obj.base_url)
            if info['protected']:
                protected = True
            if info['duration'] and not duration:
                duration = info['duration']
            if info['live']:
                live = True
            if info['variants'] and not heights:
                heights = sorted({h for h, _ in info['variants'] if h}, reverse=True)
            if _AES_128_RE.search(inline_obj.text):
                has_aes = True
        elif inline_obj is not None and inline_obj.format == 'dash':
            info = sniffer.parse_mpd(inline_obj.text)
            if info['protected']:
                protected = True
            if info['duration'] and not duration:
                duration = info['duration']
            if info['heights'] and not heights:
                heights = info['heights']
            if info['live']:
                live = True

        small = bool(sniffer._PREVIEW.search(u.path)) or (kind in ('video', 'audio') and 0 < size < sniffer.SMALL)
        parents = [canonicalize_url(parent_url)] if parent_url and canonicalize_url(parent_url) != canonicalize_url(url) else []

        cand = MediaCandidate(
            id=raw_id,
            url=url,
            canonical_url=canonicalize_url(url),
            kind=kind,
            label=label_for(kind, url, mime),
            mime=mime,
            size=size if kind in ('video', 'audio', 'image') else 0,
            size_source=size_source,
            duration=duration,
            width=int(raw.get('width') or 0),
            height=height,
            heights=heights,
            codec=str(raw.get('codec') or ''),
            live=live,
            protected=protected,
            small=small,
            page_url=page_url,
            page_title=page_title,
            referer=referer,
            poster=str(raw.get('poster') or ''),
            headers=headers,
            source=source,
            parents=parents,
            inline_manifest=inline_obj,
            detection_reason=det.reason or '内置识别',
            rule_id=det.rule_id,
            pinned=bool(raw.get('pinned')),
            focused=bool(raw.get('focused')),
            has_aes_key=has_aes,
            first_seen=now,
            last_seen=now,
            resource_type=resource_type,
            segment_kind=segment_kind,
        )

        with self._lock:
            prev = self.candidates.get(raw_id)
            if prev is not None:
                prev.merge_from(cand)
                if cand.source == 'network' or (
                    cand.source in ACTIVE_SOURCES and prev.source not in ACTIVE_SOURCES
                ):
                    prev.source = cand.source
                prev.kind = cand.kind
                prev.label = cand.label if cand.label not in ('视频', '音频', '') else prev.label
                prev.detection_reason = cand.detection_reason
                prev.rule_id = cand.rule_id
            else:
                self.candidates[raw_id] = cand
                self._trim_bucket('image' if cand.kind == 'image' else 'core')

            if inline_obj is not None:
                self.manifest_texts[raw_id] = inline_obj.text

            # URL Extraction rule (does NOT copy original credentials/headers until observed)
            if inline_obj is None and source != 'rule' and self.extraction_config.rules:
                ext_res = extract_resource(raw, self.extraction_config)
                if ext_res.url:
                    ext_id = canonicalize_url(ext_res.url)
                    if ext_id not in self.candidates:
                        ext_det = detect_resource(
                            {'url': ext_res.url, 'page_url': page_url},
                            self.discovery_config,
                            fallback_kind=ext_res.kind,
                        )
                        if ext_det.kind and ext_det.kind != 'segment':
                            self.candidates[ext_id] = MediaCandidate(
                                id=ext_id,
                                url=ext_res.url,
                                canonical_url=ext_id,
                                kind=ext_det.kind,
                                label=label_for(ext_det.kind, ext_res.url),
                                page_url=page_url,
                                page_title=page_title,
                                source='rule',
                                detection_reason=ext_det.reason or '提取规则预期类型',
                                rule_id=ext_det.rule_id,
                                extraction={
                                    'ruleId': ext_res.rule_id,
                                    'originalUrl': url,
                                    'observed': False,
                                    'kind': ext_res.kind,
                                },
                                first_seen=now,
                                last_seen=now,
                            )
                            self._trim_bucket('image' if ext_det.kind == 'image' else 'core')

        self.on_change()
        return raw_id

    def _mark_hls_aes_key(self, parent_url: str) -> None:
        if not parent_url:
            return
        canon = canonicalize_url(parent_url)
        with self._lock:
            for cand in self.candidates.values():
                if cand.canonical_url == canon or canon in cand.parents:
                    cand.has_aes_key = True

    def _trim_bucket(self, bucket: str) -> None:
        limit = _BUCKET_LIMITS.get(bucket, 300)
        items = [
            c for c in self.candidates.values()
            if ('image' if c.kind == 'image' else 'core') == bucket and not c.pinned
        ]
        if len(items) <= limit:
            return
        excess = len(items) - limit
        passive = [c for c in items if c.source not in ACTIVE_SOURCES and not c.focused]
        if passive:
            passive.sort(key=lambda c: c.last_seen)
            drop = min(excess, len(passive))
            for victim in passive[:drop]:
                self.candidates.pop(victim.id, None)
            excess -= drop
        if excess > 0:
            active = [c for c in items if c.id in self.candidates]
            active.sort(key=lambda c: c.last_seen)
            for victim in active[:excess]:
                self.candidates.pop(victim.id, None)

    def _read_playlist(self, rid: tuple[str, str], cid: str, kind: str) -> None:
        b = self._b
        if b is None or not b.alive:
            return
        try:
            body = b.cdp.call('Network.getResponseBody', {'requestId': rid[1]}, session=rid[0], timeout=8)
        except browser.BrowserError:
            return
        data = body.get('body') or ''
        if body.get('base64Encoded'):
            try:
                data = base64.b64decode(data).decode('utf-8', 'replace')
            except ValueError:
                return
        self._apply_playlist_body(cid, kind, data)

    def _apply_playlist_body(self, cid: str, kind: str, data: str) -> None:
        with self._lock:
            res = self.candidates.get(cid)
            if res is None:
                return
            self.manifest_texts[cid] = data
            if kind == 'hls':
                info = sniffer.parse_m3u8(data, res.url)
                master_id = self._variant_of.get(sniffer._addr(res.url))
                if master_id == cid:
                    master_id = None
                target = self.candidates.get(master_id) if master_id else res
                if target is None:
                    target = res
                if info['protected']:
                    target.protected = True
                if _AES_128_RE.search(data):
                    target.has_aes_key = True
                if info['master']:
                    target.heights = sorted({h for h, _ in info['variants'] if h}, reverse=True)
                    for _h, vurl in info['variants']:
                        v_addr = sniffer._addr(vurl)
                        self._variant_of[v_addr] = target.id
                        dup_id = canonicalize_url(vurl)
                        dup = self.candidates.pop(dup_id, None)
                        if dup is not None and dup.id != target.id:
                            target.duration = target.duration or dup.duration
                            target.live = target.live or dup.live
                            target.protected = target.protected or dup.protected
                            target.has_aes_key = target.has_aes_key or dup.has_aes_key
                            if dup.pinned:
                                target.pinned = True
                            if dup.focused:
                                target.focused = True
                else:
                    if not target.duration and info['duration']:
                        target.duration = info['duration']
                    if info['live']:
                        target.live = True
            else:
                info = sniffer.parse_mpd(data)
                if info['duration']:
                    res.duration = info['duration']
                if info['heights']:
                    res.heights = info['heights']
                if info['live']:
                    res.live = True
                if info['protected']:
                    res.protected = True
        self.on_change()

    def _mark_protected(self) -> None:
        with self._lock:
            for cand in self.candidates.values():
                if cand.kind in ('hls', 'dash'):
                    cand.protected = True
        self.on_change()

    def cookies_for(self, url: str) -> list[dict]:
        """Return CDP cookies matching url from live session, falling back to browser.read_cookies."""
        b, sess = self._b, self._session
        try:
            if b is not None and b.alive and sess and url.startswith('http'):
                return b.cdp.call('Network.getCookies', {'urls': [url]}, session=sess).get('cookies') or []
        except browser.BrowserError:
            pass
        host = (urlparse(url).hostname or '').lower()
        if not host:
            return []
        try:
            return [
                c for c in browser.read_cookies(_browser_for(self.current_url or url))
                if host == (c.get('domain') or '').lstrip('.').lower()
                or host.endswith('.' + (c.get('domain') or '').lstrip('.').lower())
            ]
        except browser.BrowserError:
            return []


def _apply_verified(cand: MediaCandidate, res: VerifiedStream, manifest_texts: dict[str, str]) -> MediaCandidate:
    if res.heights:
        cand.heights = list(res.heights)
    if res.duration and not cand.duration:
        cand.duration = res.duration
    if res.live:
        cand.live = True
    if res.has_aes_key:
        cand.has_aes_key = True
    if res.resolved_headers:
        cand.headers = dict(res.resolved_headers)
    if res.use_local_manifest and res.manifest_text:
        manifest_texts[cand.id] = res.manifest_text
        if cand.inline_manifest is None:
            cand.inline_manifest = InlineManifest(
                format='dash' if cand.kind == 'dash' else 'hls',
                text=res.manifest_text,
                base_url=cand.url,
                source_url=cand.url,
            )
    return cand


def sniff_headless_once(
    url: str,
    *,
    discovery_config: DiscoveryConfig | None = None,
    extraction_config: ExtractionConfig | None = None,
    deep_search: bool = True,
    max_wait: float = 28.0,
    quiet: float = 4.5,
    verified_only: bool = True,
    stopped=lambda: False,
    on_change=None,
) -> tuple[str, list[MediaCandidate], dict[str, list[dict]], dict[str, str], list[AesKeyCandidate], bool]:
    """Run one-shot headless StreamFirefly sniff and return (title, candidates, cookies_by_id, manifest_texts, aes_keys, drm)."""
    eng = StreamSnifferEngine(
        discovery_config=discovery_config,
        extraction_config=extraction_config,
        on_change=on_change,
    )
    while not browser._lock.acquire(timeout=0.2):
        if stopped():
            return '', [], {}, {}, [], False

    cookies_by_id: dict[str, list[dict]] = {}
    try:
        if stopped():
            return '', [], {}, {}, [], False
        try:
            eng.start(url, headless=True, deep_search=deep_search)
            t0 = last_t = time.monotonic()
            last_n = 0
            verified_at = 0.0
            last_probe = 0.0
            triggers = [2.5, 5.0, 8.0, 12.0]
            next_idx = 0
            checked: dict[str, VerifiedStream] = {}

            def cookies_map_for(batch: list[MediaCandidate]) -> dict[str, list[dict]]:
                out: dict[str, list[dict]] = {}
                for c in batch:
                    if not c.url.startswith('http'):
                        continue
                    try:
                        out[c.id] = eng.cookies_for(c.url)
                    except Exception:  # noqa: BLE001
                        out[c.id] = []
                return out

            while not stopped() and eng.running and time.monotonic() - t0 < max_wait:
                time.sleep(0.25)
                if stopped():
                    break
                now = time.monotonic()
                elapsed = now - t0
                if next_idx < len(triggers) and elapsed >= triggers[next_idx]:
                    next_idx += 1
                    eng.autoplay()
                    eng.rescan(autoplay=False)
                items, _keys, _title = eng.snapshot()
                n = (
                    sum(
                        1 for c in items
                        if c.source in ACTIVE_SOURCES and not c.small and not c.is_image
                    )
                    if verified_only
                    else len(items)
                )
                if n != last_n:
                    last_n, last_t = n, now

                if not verified_only:
                    has_main = any(
                        not c.small and not c.protected and not c.is_image and not c.is_audio
                        for c in items
                    )
                    if has_main and now - last_t >= quiet and elapsed >= 5.0:
                        break
                    continue

                if now - last_probe >= 1.0:
                    last_probe = now
                    batch = [
                        c for c in items
                        if c.id not in checked
                        and c.source in ACTIVE_SOURCES
                        and not c.small
                        and not c.protected
                        and not c.is_image
                        and not c.is_audio
                    ][:4]
                    if batch:
                        res_list = verify_candidates(
                            batch,
                            cookies_by_id=cookies_map_for(batch),
                            manifest_texts=dict(eng.manifest_texts),
                            max_workers=4,
                            timeout=4.0,
                            stopped=stopped,
                        )
                        for res in res_list:
                            checked[res.candidate.id] = res
                            if res.ok and not verified_at:
                                verified_at = time.monotonic()

                has_verified_main = any(
                    v.ok and not v.candidate.is_audio and not v.candidate.is_image
                    for v in checked.values()
                )
                settle = min(2.5, quiet)
                if has_verified_main and (now - verified_at >= settle) and (now - last_t >= settle) and elapsed >= 4.5:
                    break

            items, keys, title = eng.snapshot()
            manifest_texts = dict(eng.manifest_texts)

            if verified_only and not stopped():
                rem_active = [
                    c for c in items
                    if c.id not in checked
                    and c.source in ACTIVE_SOURCES
                    and not c.small
                    and not c.protected
                    and not c.is_image
                    and not c.is_audio
                ][:12]
                if rem_active:
                    for res in verify_candidates(
                        rem_active,
                        cookies_by_id=cookies_map_for(rem_active),
                        manifest_texts=manifest_texts,
                        max_workers=6,
                        timeout=4.0,
                        stopped=stopped,
                    ):
                        checked[res.candidate.id] = res

                if not any(v.ok and not v.candidate.is_audio for v in checked.values()):
                    passive_pool: list[MediaCandidate] = []
                    seen_hosts: set[tuple[str, str]] = set()
                    for c in items:
                        if (
                            c.id in checked
                            or c.small
                            or c.protected
                            or c.is_image
                            or c.is_audio
                            or not c.url.startswith('http')
                        ):
                            continue
                        hk = ((urlparse(c.url).hostname or '').lower(), c.kind)
                        if hk in seen_hosts:
                            continue
                        seen_hosts.add(hk)
                        passive_pool.append(c)
                        if len(passive_pool) >= 8:
                            break
                    if passive_pool:
                        for res in verify_candidates(
                            passive_pool,
                            cookies_by_id=cookies_map_for(passive_pool),
                            manifest_texts=manifest_texts,
                            max_workers=6,
                            timeout=4.0,
                            stopped=stopped,
                        ):
                            checked[res.candidate.id] = res

                if not any(v.ok for v in checked.values()):
                    audio_pool = [
                        c for c in items
                        if c.id not in checked
                        and c.source in ACTIVE_SOURCES
                        and not c.small
                        and not c.protected
                        and c.is_audio
                    ][:6]
                    if audio_pool:
                        for res in verify_candidates(
                            audio_pool,
                            cookies_by_id=cookies_map_for(audio_pool),
                            manifest_texts=manifest_texts,
                            max_workers=6,
                            timeout=4.0,
                            stopped=stopped,
                        ):
                            checked[res.candidate.id] = res

                ok_items = [
                    _apply_verified(v.candidate, v, manifest_texts)
                    for v in checked.values()
                    if v.ok
                ]
                ok_canons = {c.canonical_url for c in ok_items}
                items = [
                    c for c in ok_items
                    if not any(canonicalize_url(p) in ok_canons for p in _extract_proxy_param_urls(c.url))
                ]

            for cand in items:
                if stopped():
                    break
                if cand.protected or not cand.url.startswith('http'):
                    continue
                try:
                    cookies_by_id[cand.id] = eng.cookies_for(cand.url)
                except Exception:  # noqa: BLE001
                    cookies_by_id[cand.id] = []
            return title, items, cookies_by_id, manifest_texts, keys, eng.drm
        finally:
            eng.stop(close_browser=True)
    finally:
        browser._lock.release()
