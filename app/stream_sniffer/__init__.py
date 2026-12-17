"""StreamFirefly-based desktop web resource sniffer studio for link-downloader."""
from __future__ import annotations

from .engine import StreamSnifferEngine
from .manifest_server import ManifestServer
from .models import (
    AesKeyCandidate,
    DetectionResult,
    DetectionRule,
    DetectionStep,
    DiscoveryConfig,
    ExtractionConfig,
    ExtractionResult,
    ExtractionRule,
    InlineManifest,
    MediaCandidate,
)

__all__ = (
    'AesKeyCandidate',
    'DetectionResult',
    'DetectionRule',
    'DetectionStep',
    'DiscoveryConfig',
    'ExtractionConfig',
    'ExtractionResult',
    'ExtractionRule',
    'InlineManifest',
    'ManifestServer',
    'MediaCandidate',
    'StreamSnifferEngine',
    'StreamSnifferMixin',
)


def __getattr__(name: str):
    if name == 'StreamSnifferMixin':
        from .ui_studio import StreamSnifferMixin
        return StreamSnifferMixin
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
