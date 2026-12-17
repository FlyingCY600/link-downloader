"""Media discovery classification and URL extraction rules ported from StreamFirefly."""
from __future__ import annotations

import copy
import re
from urllib.parse import unquote, urldefrag, urljoin, urlparse

from .models import (
    DetectionResult,
    DetectionRule,
    DetectionStep,
    DiscoveryConfig,
    ExtractionConfig,
    ExtractionResult,
    ExtractionRule,
)

KINDS = ('video', 'audio', 'image', 'hls', 'dash', 'segment')
MAX_URL_LEN = 16384
MAX_RULES = 100
MAX_PATTERN_LEN = 512
MAX_OUTPUT_LEN = 8192

_DOMAIN_RE = re.compile(r'^(?:\*\.)?[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$', re.I)
_FLAGS_RE = re.compile(r'^(?:i?u?|u?i?)$')
_DOLLAR_TOKEN_RE = re.compile(r'\$(?![0-9]{1,2}(?![0-9]))')
_CAPTURE_RE = re.compile(r'\$([0-9]{1,2})')
_CONTROL_RE = re.compile(r'[\x00-\x20\x7f]')

_HLS_EXT_RE = re.compile(r'\.(?:m3u8|m3u)(?:$|[?#&])', re.I)
_HLS_MIME_RE = re.compile(r'(?:vnd\.apple\.mpegurl|x-mpegurl|application/mpegurl)', re.I)
_DASH_EXT_RE = re.compile(r'\.mpd(?:$|[?#&])', re.I)
_SEG_EXT_RE = re.compile(r'\.(?:ts|m4s|key)(?:$|[?#&])', re.I)
_SEG_MIME_RE = re.compile(r'^(?:video/mp2t|video/iso\.segment|audio/iso\.segment)$', re.I)
_VIDEO_EXT_RE = re.compile(
    r'\.(?:mp4|webm|mov|mkv|flv|f4v|m4v|mpeg|mpg|avi|wmv|asf|ogv|3gp)(?:$|[?#&])', re.I
)
_AUDIO_EXT_RE = re.compile(r'\.(?:mp3|m4a|aac|wav|flac|ogg|opus|wma|weba)(?:$|[?#&])', re.I)
_IMAGE_EXT_RE = re.compile(r'\.(?:jpg|jpeg|png|gif|webp)(?:$|[?#&])', re.I)
_NAMESPACE_LEAF_RE = re.compile(
    r'^(?:[a-z_][a-z0-9_]*\.){4,}(?:m3u8?|mpd|mp4|webm|mov|mkv|flv|f4v|m4v|mpeg|mpg|avi|wmv|asf|ogv|3gp|'
    r'mp3|m4a|aac|wav|flac|ogg|opus|wma|weba|ts|m4s|key)$'
)

_EXT_LABELS = {
    '.mp4': 'MP4',
    '.m4v': 'MP4',
    '.webm': 'WEBM',
    '.mov': 'MOV',
    '.mkv': 'MKV',
    '.flv': 'FLV',
    '.f4v': 'FLV',
    '.avi': 'AVI',
    '.mpeg': 'MPEG',
    '.mpg': 'MPG',
    '.wmv': 'WMV',
    '.asf': 'ASF',
    '.ogv': 'OGV',
    '.3gp': '3GP',
    '.mp3': 'MP3',
    '.m4a': 'M4A',
    '.aac': 'AAC',
    '.wav': 'WAV',
    '.flac': 'FLAC',
    '.ogg': 'OGG',
    '.opus': 'OPUS',
    '.wma': 'WMA',
    '.weba': 'WEBA',
}


def canonicalize_url(raw_url: str) -> str:
    if not raw_url:
        return ''
    try:
        clean, _frag = urldefrag(raw_url)
        return clean
    except ValueError:
        return raw_url


def host_matches(url: str, pattern: str) -> bool:
    try:
        host = (urlparse(url).hostname or '').lower()
    except ValueError:
        return False
    domain = (pattern or '').strip().lower()
    if not host or not domain:
        return False
    if domain.startswith('*.'):
        bare = domain[2:]
        return host == bare or host.endswith(domain[1:])
    return host == domain


def is_heuristic_namespace_candidate(
    url: str,
    *,
    inline_manifest=None,
    resource_type: str = '',
    mime: str = '',
    source: str = '',
) -> bool:
    if inline_manifest is not None or resource_type == 'media' or mime or source in ('network', 'dom'):
        return False
    try:
        leaf = unquote((urlparse(url).path or '').rsplit('/', 1)[-1])
    except ValueError:
        return False
    return bool(_NAMESPACE_LEAF_RE.match(leaf))


def builtin_kind(
    url: str,
    mime: str = '',
    *,
    resource_type: str = '',
    segment_kind: str = '',
    inline_format: str = '',
) -> str | None:
    clean_mime = (mime or '').lower().split(';', 1)[0].strip()
    if inline_format == 'hls' or _HLS_EXT_RE.search(url) or _HLS_MIME_RE.search(clean_mime):
        return 'hls'
    if inline_format == 'dash' or _DASH_EXT_RE.search(url) or 'dash+xml' in clean_mime:
        return 'dash'
    if segment_kind or _SEG_EXT_RE.search(url) or _SEG_MIME_RE.match(clean_mime):
        return 'segment'
    if clean_mime.startswith('video/') or _VIDEO_EXT_RE.search(url) or resource_type == 'media':
        return 'video'
    if clean_mime.startswith('audio/') or _AUDIO_EXT_RE.search(url):
        return 'audio'
    if clean_mime.startswith('image/') or _IMAGE_EXT_RE.search(url):
        return 'image'
    return None


def _url_ext(url: str) -> str:
    try:
        path = (urlparse(url).path or '').lower()
    except ValueError:
        return ''
    dot = path.rfind('.')
    return path[dot:] if dot > path.rfind('/') else ''


def label_for(kind: str, url: str, mime: str = '') -> str:
    if kind == 'hls':
        return 'HLS'
    if kind == 'dash':
        return 'DASH'
    if kind == 'segment':
        return '分片'
    if kind == 'image':
        return '图片'
    ext = _url_ext(url)
    if ext in _EXT_LABELS:
        return _EXT_LABELS[ext]
    clean_mime = (mime or '').lower().split(';', 1)[0].strip()
    if clean_mime and '/' in clean_mime:
        sub = clean_mime.split('/', 1)[1]
        if sub and sub != 'unknown':
            if sub == 'mp4':
                return 'M4A' if kind == 'audio' else 'MP4'
            if sub in ('x-flv', 'flv'):
                return 'FLV'
            if sub in ('x-matroska', 'matroska'):
                return 'MKV'
            if sub == 'mpeg':
                return 'MP3' if kind == 'audio' else 'MPEG'
            return sub.upper()[:6]
    return '音频' if kind == 'audio' else '视频'


def _regex_flags(flags: str) -> int:
    val = 0
    if 'i' in (flags or ''):
        val |= re.IGNORECASE
    return val


def _validate_domains(items) -> bool:
    if not isinstance(items, (list, tuple)) or len(items) > MAX_RULES:
        return False
    return all(isinstance(item, str) and bool(_DOMAIN_RE.match(item)) for item in items)


def validate_discovery(value) -> DiscoveryConfig:
    cfg = DiscoveryConfig.from_dict(value) if isinstance(value, dict) else copy.deepcopy(value)
    if (
        not isinstance(cfg, DiscoveryConfig)
        or cfg.version != 1
        or len(cfg.rules) > MAX_RULES
        or cfg.site_mode not in ('exclude', 'include')
        or not isinstance(cfg.detect_images, bool)
    ):
        raise ValueError('识别配置格式不支持')
    if not _validate_domains(cfg.sites):
        raise ValueError('站点应填写域名或 *.example.com')
    seen_ids = set()
    for rule in cfg.rules:
        if (
            not isinstance(rule, DetectionRule)
            or not rule.id
            or len(rule.id) > MAX_RULES
            or rule.id in seen_ids
            or len(rule.name) > MAX_RULES
            or not isinstance(rule.enabled, bool)
            or rule.action not in ('include', 'exclude')
            or rule.field not in ('extension', 'mime', 'url')
            or rule.kind not in KINDS
            or not rule.pattern
            or len(rule.pattern) > MAX_PATTERN_LEN
            or not _validate_domains(rule.sites)
        ):
            raise ValueError('识别规则字段无效')
        seen_ids.add(rule.id)
        if rule.flags and not _FLAGS_RE.match(rule.flags):
            raise ValueError('正则仅支持 i、u 标志')
        if rule.field == 'url':
            try:
                re.compile(rule.pattern, _regex_flags(rule.flags))
            except re.error as exc:
                raise ValueError(f'规则“{rule.name}”的正则无效：{exc}') from exc
        for size in (rule.min_bytes, rule.max_bytes):
            if size is not None and (isinstance(size, bool) or not isinstance(size, int) or size < 0):
                raise ValueError('大小条件必须是非负整数字节')
        if rule.min_bytes is not None and rule.max_bytes is not None and rule.min_bytes > rule.max_bytes:
            raise ValueError('最小大小不能超过最大大小')
    return cfg


def validate_extraction(value) -> ExtractionConfig:
    cfg = ExtractionConfig.from_dict(value) if isinstance(value, dict) else copy.deepcopy(value)
    if not isinstance(cfg, ExtractionConfig) or cfg.version != 1 or len(cfg.rules) > MAX_RULES:
        raise ValueError('提取配置格式无效')
    proxy_rules = [
        DetectionRule(
            id=r.id,
            name=r.name,
            enabled=r.enabled,
            action='include',
            field='url',
            pattern=r.pattern,
            flags=r.flags,
            kind=r.kind,
            sites=list(r.sites),
        )
        for r in cfg.rules
    ]
    validate_discovery(DiscoveryConfig(version=1, rules=proxy_rules, sites=[], site_mode='exclude', detect_images=False))
    for rule in cfg.rules:
        if (
            not isinstance(rule.flags, str)
            or not isinstance(rule.decode, bool)
            or not isinstance(rule.output, str)
            or not rule.output
            or len(rule.output) > MAX_OUTPUT_LEN
            or '\r' in rule.output
            or '\n' in rule.output
            or '\0' in rule.output
            or _DOLLAR_TOKEN_RE.search(rule.output)
        ):
            raise ValueError('输出模板使用 $0 至 $99 引用捕获组；不支持脚本或其他变量')
    return cfg


def detect_resource(
    item: dict,
    config: DiscoveryConfig,
    *,
    explain: bool = False,
    fallback_kind: str | None = None,
) -> DetectionResult:
    url = str(item.get('url') or '')
    mime = str(item.get('mime') or '')
    page_url = str(item.get('page_url') or item.get('pageUrl') or '')
    size = item.get('size')
    inline_manifest = item.get('inline_manifest') or item.get('inlineManifest')
    inline_format = ''
    if isinstance(inline_manifest, dict):
        inline_format = str(inline_manifest.get('format') or '')
    elif inline_manifest is not None:
        inline_format = str(getattr(inline_manifest, 'format', '') or '')

    steps: list[DetectionStep] = []

    def step(rule: DetectionRule, reason: str) -> None:
        if explain:
            steps.append(DetectionStep(rule_id=rule.id, name=rule.name, reason=reason))

    def finish(result: DetectionResult) -> DetectionResult:
        if not explain:
            return result
        recorded = {s.rule_id for s in steps}
        for rule in config.rules:
            if rule.id not in recorded:
                step(rule, '未执行：前序决策已结束识别')
        result.steps = steps
        return result

    if len(url) > MAX_URL_LEN:
        return finish(DetectionResult(kind=None, reason='地址超出长度限制'))

    site_target = page_url or url
    listed = any(host_matches(site_target, pat) for pat in config.sites)
    if (not listed) if config.site_mode == 'include' else listed:
        return finish(DetectionResult(kind=None, reason='站点规则排除'))

    unknown_size = False
    for action in ('exclude', 'include'):
        for rule in config.rules:
            if rule.action != action:
                continue
            if not rule.enabled:
                step(rule, '已禁用')
                continue
            if rule.sites and not any(host_matches(site_target, pat) for pat in rule.sites):
                step(rule, '站点不符')
                continue
            if rule.min_bytes is not None or rule.max_bytes is not None:
                if size is None or size <= 0:
                    unknown_size = True
                    step(rule, '大小未知')
                    continue
                if (rule.min_bytes is not None and size < rule.min_bytes) or (
                    rule.max_bytes is not None and size > rule.max_bytes
                ):
                    step(rule, '大小不符')
                    continue

            matched = False
            if rule.field == 'url':
                try:
                    matched = bool(re.search(rule.pattern, url, _regex_flags(rule.flags)))
                except re.error as exc:
                    step(rule, f'执行失败：{exc}')
                    return finish(DetectionResult(kind=None, reason='规则执行失败，未继续识别'))
            elif rule.field == 'extension':
                try:
                    path = (urlparse(url).path or '').lower()
                    matched = path.endswith('.' + rule.pattern.lstrip('.').lower())
                except ValueError:
                    matched = False
            else:
                clean_mime = mime.lower().split(';', 1)[0].strip()
                pat = rule.pattern.lower()
                matched = clean_mime.startswith(pat[:-1]) if pat.endswith('/*') else clean_mime == pat

            step(rule, '命中' if matched else '不匹配')
            if matched:
                verb = '排除' if action == 'exclude' else '识别'
                return finish(
                    DetectionResult(
                        kind=None if action == 'exclude' else rule.kind,
                        rule_id=rule.id,
                        reason=f'{verb}：{rule.name}',
                    )
                )

    builtin = builtin_kind(
        url,
        mime,
        resource_type=str(item.get('resource_type') or item.get('resourceType') or ''),
        segment_kind=str(item.get('segment_kind') or item.get('segmentKind') or ''),
        inline_format=inline_format,
    )
    kind = builtin or fallback_kind or None
    if kind == 'image' and not config.detect_images:
        kind = None
    if unknown_size:
        reason = '大小未知，相关规则尚未命中；采用内置识别'
    elif fallback_kind and not builtin:
        reason = '提取规则预期类型'
    else:
        reason = '内置识别'
    return finish(DetectionResult(kind=kind, reason=reason))


def extract_address(rule: ExtractionRule, raw_url: str) -> str | None:
    if not isinstance(raw_url, str) or len(raw_url) > MAX_URL_LEN:
        raise ValueError('输入地址过长')
    match = re.search(rule.pattern, raw_url, _regex_flags(rule.flags))
    if not match:
        return None

    def replace(m: re.Match) -> str:
        idx = int(m.group(1))
        try:
            val = match.group(idx)
        except IndexError as exc:
            raise ValueError('输出引用了缺失的捕获组') from exc
        if val is None:
            raise ValueError('输出引用了缺失的捕获组')
        return val

    output = _CAPTURE_RE.sub(replace, rule.output)
    if rule.decode:
        output = unquote(output)
    if not output or len(output) > MAX_URL_LEN or _CONTROL_RE.search(output):
        raise ValueError('提取地址为空、过长或包含非法字符')
    resolved = urljoin(raw_url, output)
    parsed = urlparse(resolved)
    if parsed.scheme not in ('http', 'https') or parsed.username or parsed.password or len(resolved) > MAX_URL_LEN:
        raise ValueError('仅允许不含用户名密码的 HTTP/HTTPS 地址')
    return resolved


def extract_resource(item: dict, config: ExtractionConfig) -> ExtractionResult:
    url = str(item.get('url') or '')
    page_url = str(item.get('page_url') or item.get('pageUrl') or '')
    site_target = page_url or url
    result = ExtractionResult()
    finished = False
    for rule in config.rules:
        if finished:
            reason = '未执行：前序规则已结束提取'
        elif not rule.enabled:
            reason = '已禁用'
        elif rule.sites and not any(host_matches(site_target, site) for site in rule.sites):
            reason = '站点不符'
        else:
            try:
                extracted = extract_address(rule, url)
                if extracted is None:
                    reason = '不匹配'
                else:
                    reason = '命中'
                    result.url = extracted
                    result.kind = rule.kind
                    result.rule_id = rule.id
                    finished = True
            except Exception as exc:  # noqa: BLE001
                reason = str(exc) or '提取失败'
                result.error = reason
                result.rule_id = rule.id
                finished = True
        result.steps.append(DetectionStep(rule_id=rule.id, name=rule.name, reason=reason))
    return result


def load_config(settings) -> tuple[DiscoveryConfig, ExtractionConfig, dict]:
    """Load stream sniffer configs and UI preferences from settings.extra['stream_sniffer']."""
    defaults = {'headless': True, 'deep_search': True, 'auto_parse': True}
    raw = (getattr(settings, 'extra', None) or {}).get('stream_sniffer')
    if not isinstance(raw, dict):
        return DiscoveryConfig(), ExtractionConfig(), defaults
    try:
        discovery = validate_discovery(raw.get('discovery') or {})
    except (ValueError, TypeError):
        discovery = DiscoveryConfig()
    try:
        extraction = validate_extraction(raw.get('extraction') or {})
    except (ValueError, TypeError):
        extraction = ExtractionConfig()
    prefs_raw = raw.get('prefs') if isinstance(raw.get('prefs'), dict) else {}
    prefs = {
        'headless': bool(prefs_raw.get('headless', True)),
        'deep_search': bool(prefs_raw.get('deep_search', True)),
        'auto_parse': bool(prefs_raw.get('auto_parse', True)),
    }
    return discovery, extraction, prefs


def save_config(
    settings,
    discovery: DiscoveryConfig | None = None,
    extraction: ExtractionConfig | None = None,
    prefs: dict | None = None,
) -> None:
    """Persist stream sniffer configs inside settings.extra['stream_sniffer']."""
    extra = getattr(settings, 'extra', None)
    if not isinstance(extra, dict):
        return
    cur_disc, cur_ext, cur_prefs = load_config(settings)
    if discovery is not None:
        cur_disc = validate_discovery(discovery)
    if extraction is not None:
        cur_ext = validate_extraction(extraction)
    if prefs is not None:
        cur_prefs = {
            'headless': bool(prefs.get('headless', cur_prefs['headless'])),
            'deep_search': bool(prefs.get('deep_search', cur_prefs['deep_search'])),
            'auto_parse': bool(prefs.get('auto_parse', cur_prefs['auto_parse'])),
        }
    extra['stream_sniffer'] = {
        'discovery': cur_disc.to_dict(),
        'extraction': cur_ext.to_dict(),
        'prefs': cur_prefs,
    }
