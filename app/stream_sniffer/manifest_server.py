"""Loopback HTTP server for serving inline HLS/DASH manifests and in-memory AES-128 keys."""
from __future__ import annotations

import collections
import html
import re
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urljoin

_MAX_MANIFESTS = 64
_MAX_KEYS = 64
_MAX_BYTES = 2 * 1024 * 1024
_URI_ATTR_RE = re.compile(r'URI=(?:"([^"]+)"|\'([^\']+)\')', re.I)
_HEX_KEY_RE = re.compile(r'^[a-f0-9]{32}$', re.I)


def _resolve_hls_uris(text: str, base_url: str) -> str:
    if not base_url:
        return text

    def resolve_ref(ref: str) -> str:
        trimmed = ref.strip()
        if not trimmed or re.match(r'^(?:data:|blob:|skd:|urn:)', trimmed, re.I):
            return trimmed
        return urljoin(base_url, trimmed)

    out_lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            out_lines.append(line)
            continue
        if stripped.startswith('#'):
            def repl(m: re.Match) -> str:
                val = m.group(1) if m.group(1) is not None else m.group(2)
                quote = '"' if m.group(1) is not None else "'"
                return f'URI={quote}{resolve_ref(val)}{quote}'

            out_lines.append(_URI_ATTR_RE.sub(repl, line))
        else:
            out_lines.append(resolve_ref(stripped))
    return '\n'.join(out_lines)


def _inject_hls_key(text: str, key_url: str) -> str:
    key_line = f'#EXT-X-KEY:METHOD=AES-128,URI="{key_url}"'
    lines = text.splitlines()
    if any(line.strip().upper().startswith('#EXT-X-KEY:') for line in lines):
        out = []
        for line in lines:
            if line.strip().upper().startswith('#EXT-X-KEY:'):
                if 'METHOD=NONE' in line.upper():
                    out.append(line)
                elif 'URI=' in line.upper():
                    out.append(_URI_ATTR_RE.sub(f'URI="{key_url}"', line, count=1))
                else:
                    out.append(line + f',URI="{key_url}"')
            else:
                out.append(line)
        return '\n'.join(out)

    # Master playlist has no segments of its own; only media playlists need #EXT-X-KEY
    if any(line.strip().upper().startswith('#EXT-X-STREAM-INF') for line in lines):
        return text

    insert_at = 0
    for idx, line in enumerate(lines):
        up = line.strip().upper()
        if up.startswith('#EXTM3U') or up.startswith('#EXT-X-TARGETDURATION') or up.startswith('#EXT-X-VERSION'):
            insert_at = idx + 1
    lines.insert(insert_at, key_line)
    return '\n'.join(lines)


def _inject_dash_base(text: str, base_url: str) -> str:
    if not base_url or re.search(r'<BaseURL>\s*https?://', text, re.I):
        return text
    m = re.search(r'(<(?:[\w.-]+:)?MPD\b[^>]*>)', text, re.I)
    if not m:
        return text
    escaped = html.escape(base_url, quote=False)
    pos = m.end()
    return text[:pos] + f'\n  <BaseURL>{escaped}</BaseURL>' + text[pos:]


class ManifestServer:
    """Lazy loopback HTTP server hosting inline HLS/DASH manifests and optional AES-128 keys."""

    def __init__(self):
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._port = 0
        self._manifests: collections.OrderedDict[str, tuple[bytes, str]] = collections.OrderedDict()
        self._keys: collections.OrderedDict[str, bytes] = collections.OrderedDict()

    @property
    def port(self) -> int:
        with self._lock:
            return self._port

    def _ensure_started(self) -> int:
        if self._server is not None:
            return self._port
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, format, *args):  # noqa: A002, ARG002
                return

            def handle(self):
                try:
                    super().handle()
                except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, OSError):
                    return

            def do_HEAD(self):  # noqa: N802
                self._serve(head_only=True)

            def do_GET(self):  # noqa: N802
                self._serve(head_only=False)

            def _serve(self, head_only: bool) -> None:
                path = (self.path or '').split('?', 1)[0]
                payload = None
                ctype = 'application/octet-stream'
                with parent._lock:
                    if path.startswith('/m/'):
                        token = path[3:]
                        item = parent._manifests.get(token)
                        if item is not None:
                            payload, ctype = item
                            parent._manifests.move_to_end(token)
                    elif path.startswith('/k/'):
                        token = path[3:]
                        key_bytes = parent._keys.get(token)
                        if key_bytes is not None:
                            payload = key_bytes
                            parent._keys.move_to_end(token)
                try:
                    if payload is None:
                        self.send_response(404)
                        self.send_header('Content-Length', '0')
                        self.send_header('Cache-Control', 'no-store')
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header('Content-Type', ctype)
                    self.send_header('Content-Length', str(len(payload)))
                    self.send_header('Cache-Control', 'no-store')
                    self.end_headers()
                    if not head_only:
                        self.wfile.write(payload)
                except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, OSError):
                    return

        srv = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        srv.daemon_threads = True
        self._server = srv
        self._port = srv.server_address[1]
        self._thread = threading.Thread(target=srv.serve_forever, daemon=True, name='ss-manifest-srv')
        self._thread.start()
        return self._port

    def register_manifest(self, text: str, fmt: str, base_url: str = '', aes_key_hex: str = '') -> str:
        """Register an in-memory HLS or DASH manifest and return its loopback URL."""
        fmt_norm = (fmt or 'hls').lower()
        if fmt_norm not in ('hls', 'dash'):
            raise ValueError(f'不支持的清单格式：{fmt}')
        if not isinstance(text, str) or not text.strip():
            raise ValueError('清单内容为空')

        with self._lock:
            port = self._ensure_started()
            body = text
            if fmt_norm == 'hls':
                body = _resolve_hls_uris(body, base_url)
                if aes_key_hex:
                    clean_hex = aes_key_hex.strip().lower()
                    if not _HEX_KEY_RE.match(clean_hex):
                        raise ValueError('AES-128 密钥必须是 32 位十六进制字符串')
                    key_token = secrets.token_urlsafe(18) + '.key'
                    self._keys[key_token] = bytes.fromhex(clean_hex)
                    while len(self._keys) > _MAX_KEYS:
                        self._keys.popitem(last=False)
                    key_url = f'http://127.0.0.1:{port}/k/{key_token}'
                    body = _inject_hls_key(body, key_url)
                ext = 'm3u8'
                ctype = 'application/vnd.apple.mpegurl; charset=utf-8'
            else:
                body = _inject_dash_base(body, base_url)
                ext = 'mpd'
                ctype = 'application/dash+xml; charset=utf-8'

            data = body.encode('utf-8')
            if len(data) > _MAX_BYTES:
                raise ValueError('清单体积超出限制')
            token = f'{secrets.token_urlsafe(24)}.{ext}'
            self._manifests[token] = (data, ctype)
            while len(self._manifests) > _MAX_MANIFESTS:
                self._manifests.popitem(last=False)
            return f'http://127.0.0.1:{port}/m/{token}'

    def shutdown(self) -> None:
        with self._lock:
            srv, self._server = self._server, None
            thread, self._thread = self._thread, None
            self._port = 0
            self._manifests.clear()
            self._keys.clear()
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:  # noqa: BLE001
                pass
            try:
                srv.server_close()
            except Exception:  # noqa: BLE001
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.5)
