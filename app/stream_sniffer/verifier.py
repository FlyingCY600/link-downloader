"""Active stream downloadability verifier for discovered web media candidates."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
import re
from urllib.parse import urljoin, urlparse

from .. import sniffer
from .models import MediaCandidate

_UA_HEADLESS_RE = re.compile(r'HeadlessChrome/', re.I)
_CHROME_FALLBACK_UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
)
_SAFE_REQ_HEADERS = frozenset({'user-agent', 'referer', 'origin', 'accept', 'accept-language'})
_HTML_CT_RE = re.compile(r'^(?:text/html|application/xhtml\+xml|application/json)\b', re.I)
_NON_MEDIA_CT_RE = re.compile(r'^(?:text/|image/|application/(?:json|javascript|ecmascript|xml)\b)', re.I)
_ERR_PREFIX_RE = re.compile(
    r'^(?:<!doctype\b|<html\b|<head\b|<body\b|<script\b|<title\b|<\?xml\b|<error\b|\{"(?:code|err|error|msg|message|status)"\s*:)',
    re.I,
)
_ERR_PHRASE_RE = re.compile(
    r'^(?:40[0134]\b|404\s+not\s+found|403\s+forbidden|access\s+denied|forbidden|not\s+found|unauthorized|error\s*:)',
    re.I,
)
_MAP_URI_RE = re.compile(r'^#EXT-X-MAP:[^\n]*?\bURI="([^"]+)"', re.I | re.M)
_MPD_BASE_RE = re.compile(r'<BaseURL\b[^>]*>([^<\s][^<]*)</BaseURL>', re.I)
_MPD_INIT_RE = re.compile(r'\binitialization="([^"]+)"', re.I)
_MPD_REP_ID_RE = re.compile(r'<Representation\b[^>]*?\bid="([^"]+)"', re.I)
_PROBE_BYTES = 65536


@dataclass
class VerifiedStream:
    """Result of verifying whether a candidate stream actually resolves to downloadable media."""

    candidate: MediaCandidate
    ok: bool
    reason: str = ''
    status_code: int = 0
    heights: list[int] = field(default_factory=list)
    duration: float = 0.0
    live: bool = False
    protected: bool = False
    has_aes_key: bool = False
    resolved_url: str = ''
    resolved_headers: dict[str, str] = field(default_factory=dict)
    manifest_text: str = ''
    use_local_manifest: bool = False


def sanitize_headers(headers: dict[str, str] | None, referer: str = '') -> dict[str, str]:
    """Normalize browser headers for downloader probes, stripping HeadlessChrome markers."""
    out: dict[str, str] = {}
    for k, v in (headers or {}).items():
        if not k or v is None:
            continue
        lk = str(k).lower()
        if lk not in _SAFE_REQ_HEADERS:
            continue
        val = str(v).strip()
        if not val:
            continue
        if lk == 'user-agent':
            val = _UA_HEADLESS_RE.sub('Chrome/', val)
            out['User-Agent'] = val
        elif lk == 'referer':
            out['Referer'] = val
        elif lk == 'origin':
            out['Origin'] = val
        else:
            out[str(k)] = val
    if 'User-Agent' not in out:
        out['User-Agent'] = _CHROME_FALLBACK_UA
    ref = (referer or '').strip()
    if ref and 'Referer' not in out and ref.startswith(('http://', 'https://')):
        out['Referer'] = ref
    return out


def _strip_origin_referer(headers: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in headers.items() if k.lower() not in ('referer', 'origin')}


def is_html_or_text_error(body: bytes | str, content_type: str = '') -> bool:
    """Return True when an HTTP response payload is HTML/XML/JSON or an explicit text error instead of media."""
    ctype = (content_type or '').lower().split(';', 1)[0].strip()
    if _HTML_CT_RE.match(ctype):
        return True
    if isinstance(body, bytes):
        if b'\x00' in body[:512]:
            return False
        head = body[:1024].decode('utf-8', 'ignore').lstrip('\ufeff \t\r\n')
    else:
        head = body[:1024].lstrip('\ufeff \t\r\n')
    if not head:
        return False
    if _ERR_PREFIX_RE.match(head):
        return True
    if len(head) < 512 and _ERR_PHRASE_RE.match(head):
        return True
    return False


def _new_session():
    try:
        from curl_cffi import requests as cr
        return cr.Session(impersonate='chrome')
    except ImportError:
        import requests
        return requests.Session()


def _cookies_for_url(cookies, url: str) -> dict[str, str]:
    if not cookies:
        return {}
    host = (urlparse(url).hostname or '').lower()
    out: dict[str, str] = {}
    for c in cookies:
        if isinstance(c, dict):
            name = c.get('name') or ''
            val = c.get('value') or ''
            dom = (c.get('domain') or '').lstrip('.').lower()
        else:
            name = getattr(c, 'name', '') or ''
            val = getattr(c, 'value', '') or ''
            dom = (getattr(c, 'domain', '') or '').lstrip('.').lower()
        if not name:
            continue
        if not dom or not host or host == dom or host.endswith('.' + dom):
            out[str(name)] = str(val)
    return out


def _http_probe(
    sess,
    url: str,
    headers: dict[str, str],
    cookies,
    *,
    timeout: float,
    byte_range: str = '',
    max_bytes: int = 262144,
    stopped=lambda: False,
) -> tuple[int, str, bytes, dict[str, str], str]:
    """Perform GET probe, retrying once without Referer/Origin on 401/403/404 or connection failure."""
    req_timeout = (min(3.5, timeout), timeout)

    attempts = [headers]
    stripped = _strip_origin_referer(headers)
    if stripped != headers:
        attempts.append(stripped)

    last_status = 0
    last_ct = ''
    last_data = b''
    last_used = headers
    last_err = ''

    for idx, hdr_base in enumerate(attempts):
        if stopped():
            return last_status, last_ct, last_data, last_used, 'stopped'
        send_hdr = dict(hdr_base)
        if byte_range:
            send_hdr['Range'] = byte_range
        c_dict = _cookies_for_url(cookies, url)
        try:
            try:
                resp = sess.get(
                    url,
                    headers=send_hdr,
                    cookies=c_dict or None,
                    timeout=req_timeout,
                    allow_redirects=True,
                    stream=True,
                )
            except TypeError:
                resp = sess.get(
                    url,
                    headers=send_hdr,
                    cookies=c_dict or None,
                    timeout=timeout,
                    allow_redirects=True,
                    stream=True,
                )
        except Exception as exc:  # noqa: BLE001
            last_err = type(exc).__name__
            continue

        try:
            status = int(getattr(resp, 'status_code', 0) or 0)
            ct = str((getattr(resp, 'headers', None) or {}).get('Content-Type') or '')
            buf = bytearray()
            try:
                for chunk in resp.iter_content(chunk_size=16384):
                    if stopped():
                        return status, ct, bytes(buf[:max_bytes]), hdr_base, 'stopped'
                    if not chunk:
                        continue
                    buf.extend(chunk)
                    if len(buf) >= max_bytes:
                        break
            except Exception:  # noqa: BLE001
                if not buf:
                    raw = getattr(resp, 'content', b'') or b''
                    buf.extend(raw[:max_bytes])
            data = bytes(buf[:max_bytes])
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass

        last_status, last_ct, last_data, last_used = status, ct, data, hdr_base
        if 200 <= status < 300:
            return status, ct, data, hdr_base, ''
        last_err = f'http_{status}'
        if idx == 0 and status in (401, 403, 404):
            continue
        break

    return last_status, last_ct, last_data, last_used, last_err or 'request_failed'


def _first_hls_segment_url(playlist_text: str, base_url: str) -> str:
    m = _MAP_URI_RE.search(playlist_text)
    if m:
        u = urljoin(base_url, m.group(1).strip())
        if u.startswith(('http://', 'https://')):
            return u
    for raw in playlist_text.splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        u = urljoin(base_url, line)
        if u.startswith(('http://', 'https://')):
            return u
    return ''


def _probe_segment(
    sess,
    seg_url: str,
    headers: dict[str, str],
    cookies,
    timeout: float,
    stopped=lambda: False,
) -> tuple[bool, int, dict[str, str], str]:
    status, ct, data, used_hdr, err = _http_probe(
        sess,
        seg_url,
        headers,
        cookies,
        timeout=timeout,
        byte_range=f'bytes=0-{_PROBE_BYTES - 1}',
        max_bytes=_PROBE_BYTES,
        stopped=stopped,
    )
    if not 200 <= status < 300:
        return False, status, used_hdr, err or f'segment_http_{status}'
    if not data:
        return False, status, used_hdr, 'empty_segment'
    if is_html_or_text_error(data, ct):
        return False, status, used_hdr, 'segment_html_error'
    return True, status, used_hdr, 'ok'


def _verify_hls(
    sess,
    cand: MediaCandidate,
    headers: dict[str, str],
    cookies,
    manifest_text: str,
    timeout: float,
    stopped,
) -> VerifiedStream:
    text = ''
    base_url = cand.url
    use_local = False
    used_headers = headers
    last_status = 0

    if cand.inline_manifest is not None and cand.inline_manifest.format == 'hls' and cand.inline_manifest.text:
        text = cand.inline_manifest.text
        base_url = cand.inline_manifest.base_url or cand.url
        use_local = True
    else:
        status, ct, data, used_headers, err = _http_probe(
            sess, cand.url, headers, cookies, timeout=timeout, max_bytes=1024 * 1024, stopped=stopped
        )
        last_status = status
        decoded = data.decode('utf-8', 'ignore') if data else ''
        if 200 <= status < 300 and '#EXTM3U' in decoded and not _HTML_CT_RE.match(ct.lower().split(';', 1)[0].strip()):
            text = decoded
        elif manifest_text and '#EXTM3U' in manifest_text:
            text = manifest_text
            use_local = True
        else:
            return VerifiedStream(
                cand,
                ok=False,
                reason=err or 'invalid_m3u8',
                status_code=last_status,
                resolved_headers=used_headers,
            )

    info = sniffer.parse_m3u8(text, base_url)
    if info['protected']:
        return VerifiedStream(cand, ok=False, reason='drm', protected=True, status_code=last_status)

    heights = sorted({h for h, _ in info['variants'] if h}, reverse=True) or list(cand.heights)
    duration = info['duration'] or cand.duration
    live = bool(info['live'] or cand.live)
    has_aes = bool(cand.has_aes_key or re.search(r'METHOD=AES-128\b', text, re.I))

    media_text = text
    media_base = base_url
    if info['master'] and info['variants']:
        ordered_variants = sorted(info['variants'], key=lambda pair: pair[0] or 0, reverse=True)
        chosen_ok = False
        last_v_reason = 'variant_failed'
        for _h, vurl in ordered_variants[:2]:
            if stopped():
                return VerifiedStream(cand, ok=False, reason='stopped')
            v_status, v_ct, v_data, v_hdr, v_err = _http_probe(
                sess, vurl, used_headers, cookies, timeout=timeout, max_bytes=1024 * 1024, stopped=stopped
            )
            last_status = v_status or last_status
            v_dec = v_data.decode('utf-8', 'ignore') if v_data else ''
            if not (200 <= v_status < 300 and '#EXTM3U' in v_dec and not _HTML_CT_RE.match(v_ct.lower().split(';', 1)[0].strip())):
                last_v_reason = v_err or f'variant_http_{v_status}'
                continue
            v_info = sniffer.parse_m3u8(v_dec, vurl)
            if v_info['protected']:
                return VerifiedStream(cand, ok=False, reason='drm', protected=True, status_code=v_status)
            duration = duration or v_info['duration']
            live = live or bool(v_info['live'])
            has_aes = has_aes or bool(re.search(r'METHOD=AES-128\b', v_dec, re.I))
            seg_url = _first_hls_segment_url(v_dec, vurl)
            if not seg_url:
                last_v_reason = 'empty_variant'
                continue
            seg_ok, seg_status, seg_hdr, seg_reason = _probe_segment(
                sess, seg_url, v_hdr, cookies, timeout, stopped=stopped
            )
            last_status = seg_status or last_status
            if seg_ok:
                media_text, media_base, used_headers = v_dec, vurl, seg_hdr
                chosen_ok = True
                break
            last_v_reason = seg_reason
        if not chosen_ok:
            return VerifiedStream(
                cand,
                ok=False,
                reason=last_v_reason,
                status_code=last_status,
                heights=heights,
                duration=duration,
                live=live,
                has_aes_key=has_aes,
                resolved_headers=used_headers,
            )
    else:
        seg_url = _first_hls_segment_url(media_text, media_base)
        if not seg_url:
            return VerifiedStream(cand, ok=False, reason='empty_playlist', status_code=last_status)
        seg_ok, seg_status, used_headers, seg_reason = _probe_segment(
            sess, seg_url, used_headers, cookies, timeout, stopped=stopped
        )
        last_status = seg_status or last_status
        if not seg_ok:
            return VerifiedStream(
                cand,
                ok=False,
                reason=seg_reason,
                status_code=last_status,
                heights=heights,
                duration=duration,
                live=live,
                has_aes_key=has_aes,
                resolved_headers=used_headers,
            )

    return VerifiedStream(
        cand,
        ok=True,
        reason='ok',
        status_code=last_status or 200,
        heights=heights,
        duration=duration,
        live=live,
        protected=False,
        has_aes_key=has_aes,
        resolved_url=cand.url,
        resolved_headers=used_headers,
        manifest_text=text if use_local else '',
        use_local_manifest=use_local,
    )


def _first_dash_probe_url(mpd_text: str, base_url: str) -> str:
    rep_m = _MPD_REP_ID_RE.search(mpd_text)
    rep_id = rep_m.group(1) if rep_m else ''
    for regex in (_MPD_BASE_RE, _MPD_INIT_RE):
        m = regex.search(mpd_text)
        if not m:
            continue
        raw = m.group(1).strip()
        if '$RepresentationID$' in raw and rep_id:
            raw = raw.replace('$RepresentationID$', rep_id)
        if '$' in raw:
            continue
        u = urljoin(base_url, raw)
        if u.startswith(('http://', 'https://')):
            return u
    return ''


def _verify_dash(
    sess,
    cand: MediaCandidate,
    headers: dict[str, str],
    cookies,
    manifest_text: str,
    timeout: float,
    stopped=lambda: False,
) -> VerifiedStream:
    text = ''
    base_url = cand.url
    use_local = False
    used_headers = headers
    last_status = 0

    if cand.inline_manifest is not None and cand.inline_manifest.format == 'dash' and cand.inline_manifest.text:
        text = cand.inline_manifest.text
        base_url = cand.inline_manifest.base_url or cand.url
        use_local = True
    else:
        status, ct, data, used_headers, err = _http_probe(
            sess, cand.url, headers, cookies, timeout=timeout, max_bytes=1024 * 1024, stopped=stopped
        )
        last_status = status
        dec = data.decode('utf-8', 'ignore') if data else ''
        if 200 <= status < 300 and '<MPD' in dec and not _HTML_CT_RE.match(ct.lower().split(';', 1)[0].strip()):
            text = dec
        elif manifest_text and '<MPD' in manifest_text:
            text = manifest_text
            use_local = True
        else:
            return VerifiedStream(cand, ok=False, reason=err or 'invalid_mpd', status_code=last_status)

    info = sniffer.parse_mpd(text)
    if info['protected']:
        return VerifiedStream(cand, ok=False, reason='drm', protected=True, status_code=last_status)

    probe_url = _first_dash_probe_url(text, base_url)
    if probe_url:
        seg_ok, seg_status, used_headers, seg_reason = _probe_segment(
            sess, probe_url, used_headers, cookies, timeout, stopped=stopped
        )
        last_status = seg_status or last_status
        if not seg_ok:
            return VerifiedStream(cand, ok=False, reason=seg_reason, status_code=last_status)

    return VerifiedStream(
        cand,
        ok=True,
        reason='ok',
        status_code=last_status or 200,
        heights=info['heights'] or list(cand.heights),
        duration=info['duration'] or cand.duration,
        live=bool(info['live'] or cand.live),
        resolved_url=cand.url,
        resolved_headers=used_headers,
        manifest_text=text if use_local else '',
        use_local_manifest=use_local,
    )


def _verify_direct(
    sess,
    cand: MediaCandidate,
    headers: dict[str, str],
    cookies,
    timeout: float,
    stopped=lambda: False,
) -> VerifiedStream:
    status, ct, data, used_hdr, err = _http_probe(
        sess,
        cand.url,
        headers,
        cookies,
        timeout=timeout,
        byte_range=f'bytes=0-{_PROBE_BYTES - 1}',
        max_bytes=_PROBE_BYTES,
        stopped=stopped,
    )
    if not 200 <= status < 300:
        return VerifiedStream(cand, ok=False, reason=err or f'http_{status}', status_code=status)
    if not data:
        return VerifiedStream(cand, ok=False, reason='empty_body', status_code=status)
    ctype = (ct or '').lower().split(';', 1)[0].strip()
    if cand.is_image:
        if is_html_or_text_error(data, ct):
            return VerifiedStream(cand, ok=False, reason='html_error', status_code=status)
    elif _NON_MEDIA_CT_RE.match(ctype) or is_html_or_text_error(data, ct):
        return VerifiedStream(cand, ok=False, reason='non_media_payload', status_code=status)
    return VerifiedStream(
        cand,
        ok=True,
        reason='ok',
        status_code=status,
        heights=list(cand.heights),
        duration=cand.duration,
        live=cand.live,
        resolved_url=cand.url,
        resolved_headers=used_hdr,
    )


def verify_candidate(
    cand: MediaCandidate,
    *,
    cookies=None,
    manifest_text: str = '',
    timeout: float = 6.0,
    stopped=lambda: False,
) -> VerifiedStream:
    """Verify that cand points to a reachable, non-DRM, non-404 downloadable media stream."""
    if cand.protected:
        return VerifiedStream(cand, ok=False, reason='drm', protected=True)
    if not cand.url.startswith(('http://', 'https://')) and cand.inline_manifest is None:
        return VerifiedStream(cand, ok=False, reason='unsupported_scheme')
    if stopped():
        return VerifiedStream(cand, ok=False, reason='stopped')

    headers = sanitize_headers(cand.headers, referer=cand.referer or cand.page_url)
    sess = _new_session()
    try:
        if cand.kind == 'hls' or (cand.inline_manifest is not None and cand.inline_manifest.format == 'hls'):
            return _verify_hls(sess, cand, headers, cookies, manifest_text, timeout, stopped)
        if cand.kind == 'dash' or (cand.inline_manifest is not None and cand.inline_manifest.format == 'dash'):
            return _verify_dash(sess, cand, headers, cookies, manifest_text, timeout, stopped)
        return _verify_direct(sess, cand, headers, cookies, timeout, stopped)
    finally:
        try:
            sess.close()
        except Exception:  # noqa: BLE001
            pass


def verify_candidates(
    candidates: list[MediaCandidate],
    *,
    cookies_by_id: dict[str, list] | None = None,
    manifest_texts: dict[str, str] | None = None,
    max_workers: int = 6,
    timeout: float = 6.0,
    stopped=lambda: False,
) -> list[VerifiedStream]:
    """Verify candidates concurrently in input order."""
    if not candidates:
        return []
    ck_map = cookies_by_id or {}
    txt_map = manifest_texts or {}
    workers = min(max(1, max_workers), len(candidates))
    results: list[VerifiedStream | None] = [None] * len(candidates)

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix='ss-verify') as pool:
        fut_to_idx = {
            pool.submit(
                verify_candidate,
                c,
                cookies=ck_map.get(c.id),
                manifest_text=txt_map.get(c.id, ''),
                timeout=timeout,
                stopped=stopped,
            ): idx
            for idx, c in enumerate(candidates)
        }
        for fut in as_completed(fut_to_idx):
            idx = fut_to_idx[fut]
            try:
                results[idx] = fut.result()
            except Exception as exc:  # noqa: BLE001
                results[idx] = VerifiedStream(candidates[idx], ok=False, reason=str(exc) or type(exc).__name__)

    return [r if r is not None else VerifiedStream(c, ok=False, reason='unknown') for r, c in zip(results, candidates)]
