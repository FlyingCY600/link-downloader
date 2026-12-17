"""Data models for the StreamFirefly-based web resource sniffer studio."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field as dc_field
from urllib.parse import urlparse


def _mime_rank(value: str) -> int:
    mime = (value or '').lower().split(';', 1)[0].strip()
    if 'mpegurl' in mime or 'dash+xml' in mime:
        return 4
    if re.match(r'^(?:video|audio|image)/(?!unknown)', mime):
        return 3
    if re.match(r'^(?:video|audio|image)/', mime):
        return 1
    return 0


def _size_priority(source: str) -> int:
    if source == 'content-range':
        return 2
    if source == 'content-length':
        return 1
    return 0


@dataclass
class InlineManifest:
    """In-memory HLS or DASH manifest captured from POST, Blob, data URI, or JS hooks."""

    format: str
    text: str
    base_url: str
    source_url: str = ''

    def digest(self) -> str:
        payload = f'{self.format}\n{self.base_url}\n{self.text}'.encode('utf-8', 'replace')
        return f'inline-{self.format}:' + hashlib.sha256(payload).hexdigest()


@dataclass
class MediaCandidate:
    """A discovered media resource candidate in the current sniffer session."""

    id: str
    url: str
    canonical_url: str
    kind: str
    label: str
    mime: str = ''
    size: int = 0
    size_source: str = ''
    duration: float = 0.0
    width: int = 0
    height: int = 0
    heights: list[int] = dc_field(default_factory=list)
    codec: str = ''
    live: bool = False
    protected: bool = False
    small: bool = False
    page_url: str = ''
    page_title: str = ''
    referer: str = ''
    poster: str = ''
    headers: dict[str, str] = dc_field(default_factory=dict)
    source: str = 'network'
    parents: list[str] = dc_field(default_factory=list)
    inline_manifest: InlineManifest | None = None
    detection_reason: str = '内置识别'
    rule_id: str = ''
    extraction: dict | None = None
    pinned: bool = False
    focused: bool = False
    has_aes_key: bool = False
    first_seen: float = 0.0
    last_seen: float = 0.0
    # Raw metadata preserved for rule re-evaluation without network re-fetching
    resource_type: str = ''
    segment_kind: str = ''

    @property
    def host(self) -> str:
        return urlparse(self.url).hostname or ''

    @property
    def is_audio(self) -> bool:
        return self.kind == 'audio' or self.mime == 'audio/unknown'

    @property
    def is_image(self) -> bool:
        return self.kind == 'image'

    def stable_id(self) -> str:
        """Deterministic short ID for download history deduplication."""
        u = urlparse(self.url)
        key = f'{self.kind}:{u.hostname or ""}{u.path}'
        if self.inline_manifest is not None:
            key = self.inline_manifest.digest()
        return 'ss_' + hashlib.sha1(key.encode('utf-8', 'replace')).hexdigest()[:12]

    def merge_from(self, other: MediaCandidate) -> None:
        """Merge newly observed metadata into this candidate using StreamFirefly priority rules."""
        if _mime_rank(other.mime) > _mime_rank(self.mime):
            self.mime = other.mime
        elif not self.mime and other.mime:
            self.mime = other.mime

        other_prio = _size_priority(other.size_source)
        self_prio = _size_priority(self.size_source)
        if other.size and (
            other_prio > self_prio
            or (other_prio == self_prio and other.size > self.size)
            or not self.size
        ):
            self.size = other.size
            self.size_source = other.size_source
            self.small = other.small

        if other.duration and (not self.duration or other.duration > self.duration):
            self.duration = other.duration
        if other.width and not self.width:
            self.width = other.width
        if other.height and not self.height:
            self.height = other.height
        if other.heights and not self.heights:
            self.heights = list(other.heights)
        if other.codec and not self.codec:
            self.codec = other.codec
        if other.live:
            self.live = True
        if other.protected:
            self.protected = True
        if other.has_aes_key:
            self.has_aes_key = True
        if other.page_url and not self.page_url:
            self.page_url = other.page_url
        if other.page_title and not self.page_title:
            self.page_title = other.page_title
        if other.referer and not self.referer:
            self.referer = other.referer
        if other.poster and not self.poster:
            self.poster = other.poster
        if other.headers and not self.headers:
            self.headers = dict(other.headers)
        elif other.headers:
            for k, v in other.headers.items():
                self.headers.setdefault(k, v)
        if other.inline_manifest is not None and self.inline_manifest is None:
            self.inline_manifest = other.inline_manifest
        if other.parents:
            merged_parents = list(self.parents)
            for p in other.parents:
                if p and p != self.canonical_url and p not in merged_parents:
                    merged_parents.append(p)
            self.parents = merged_parents[-8:]
        if self.extraction is not None:
            observed = bool(self.extraction.get('observed')) or other.source == 'network'
            self.extraction = {**self.extraction, 'observed': observed}
        if other.pinned:
            self.pinned = True
        if other.focused:
            self.focused = True
        if other.last_seen > self.last_seen:
            self.last_seen = other.last_seen
        if other.first_seen and (not self.first_seen or other.first_seen < self.first_seen):
            self.first_seen = other.first_seen
        if other.label and self.label in ('视频', '音频', '图片', ''):
            self.label = other.label


@dataclass
class AesKeyCandidate:
    """Suspected 16-byte AES-128 key discovered during Deep Search (memory-only)."""

    hex: str
    source: str
    found_at: float = 0.0


@dataclass
class DetectionRule:
    id: str
    name: str
    enabled: bool = True
    action: str = 'include'     # 'include' | 'exclude'
    field: str = 'url'          # 'extension' | 'mime' | 'url'
    pattern: str = ''
    flags: str = ''
    kind: str = 'video'
    min_bytes: int | None = None
    max_bytes: int | None = None
    sites: list[str] = dc_field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            'id': self.id,
            'name': self.name,
            'enabled': bool(self.enabled),
            'action': self.action,
            'field': self.field,
            'pattern': self.pattern,
            'flags': self.flags,
            'kind': self.kind,
            'minBytes': self.min_bytes,
            'maxBytes': self.max_bytes,
            'sites': list(self.sites),
        }

    @classmethod
    def from_dict(cls, data: dict) -> DetectionRule:
        return cls(
            id=str(data.get('id') or ''),
            name=str(data.get('name') or ''),
            enabled=bool(data.get('enabled', True)),
            action=str(data.get('action') or 'include'),
            field=str(data.get('field') or 'url'),
            pattern=str(data.get('pattern') or ''),
            flags=str(data.get('flags') or ''),
            kind=str(data.get('kind') or 'video'),
            min_bytes=data.get('minBytes') if data.get('minBytes') is not None else data.get('min_bytes'),
            max_bytes=data.get('maxBytes') if data.get('maxBytes') is not None else data.get('max_bytes'),
            sites=list(data.get('sites') or []),
        )


@dataclass
class DiscoveryConfig:
    version: int = 1
    rules: list[DetectionRule] = dc_field(default_factory=list)
    sites: list[str] = dc_field(default_factory=list)
    site_mode: str = 'exclude'  # 'exclude' | 'include'
    detect_images: bool = False

    def to_dict(self) -> dict:
        return {
            'version': 1,
            'rules': [r.to_dict() for r in self.rules],
            'sites': list(self.sites),
            'siteMode': self.site_mode,
            'detectImages': bool(self.detect_images),
        }

    @classmethod
    def from_dict(cls, data: dict | None) -> DiscoveryConfig:
        if not isinstance(data, dict):
            return cls()
        return cls(
            version=int(data.get('version', 1)),
            rules=[DetectionRule.from_dict(r) for r in (data.get('rules') or []) if isinstance(r, dict)],
            sites=list(data.get('sites') or []),
            site_mode=str(data.get('siteMode') or data.get('site_mode') or 'exclude'),
            detect_images=bool(data.get('detectImages', data.get('detect_images', False))),
        )


@dataclass
class DetectionStep:
    rule_id: str
    name: str
    reason: str


@dataclass
class DetectionResult:
    kind: str | None
    rule_id: str = ''
    reason: str = ''
    steps: list[DetectionStep] = dc_field(default_factory=list)


@dataclass
class ExtractionRule:
    id: str
    name: str
    enabled: bool = True
    sites: list[str] = dc_field(default_factory=list)
    pattern: str = ''
    flags: str = ''
    output: str = '$0'
    decode: bool = False
    kind: str = 'video'

    def to_dict(self) -> dict:
        return {
            'id': self.id,
            'name': self.name,
            'enabled': bool(self.enabled),
            'sites': list(self.sites),
            'pattern': self.pattern,
            'flags': self.flags,
            'output': self.output,
            'decode': bool(self.decode),
            'kind': self.kind,
        }

    @classmethod
    def from_dict(cls, data: dict) -> ExtractionRule:
        return cls(
            id=str(data.get('id') or ''),
            name=str(data.get('name') or ''),
            enabled=bool(data.get('enabled', True)),
            sites=list(data.get('sites') or []),
            pattern=str(data.get('pattern') or ''),
            flags=str(data.get('flags') or ''),
            output=str(data.get('output') or '$0'),
            decode=bool(data.get('decode', False)),
            kind=str(data.get('kind') or 'video'),
        )


@dataclass
class ExtractionConfig:
    version: int = 1
    rules: list[ExtractionRule] = dc_field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            'version': 1,
            'rules': [r.to_dict() for r in self.rules],
        }

    @classmethod
    def from_dict(cls, data: dict | None) -> ExtractionConfig:
        if not isinstance(data, dict):
            return cls()
        return cls(
            version=int(data.get('version', 1)),
            rules=[ExtractionRule.from_dict(r) for r in (data.get('rules') or []) if isinstance(r, dict)],
        )


@dataclass
class ExtractionResult:
    url: str = ''
    kind: str = ''
    rule_id: str = ''
    error: str = ''
    steps: list[DetectionStep] = dc_field(default_factory=list)
