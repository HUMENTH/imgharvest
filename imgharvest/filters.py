"""Filters that drop icons, tracking pixels, sprites and tiny thumbnails."""
from __future__ import annotations

import re
from typing import Optional
from urllib.parse import urlsplit

from .config import CrawlConfig

BUILTIN_BLOCKLIST = [
    r"favicon",
    r"sprite",
    r"apple-touch-icon|android-chrome|ic_launcher",
    r"(?:^|[/_.\-])(?:1x1|spacer|pixel|beacon)(?:[/_.\-?]|$)",
    r"/(?:track|tracking|analytics|beacons?|pixel)/",
    r"/ads?/",
    r"(?:doubleclick|googlesyndication|google-analytics|googletagmanager|googleadservices"
    r"|scorecardresearch|quantserve|adsystem|adservice)\.",
    r"facebook\.com/tr\b",
]


class UrlFilter:
    """Cheap pre-download check (no network needed)."""

    def __init__(self, cfg: CrawlConfig):
        pats = (list(BUILTIN_BLOCKLIST) if cfg.builtin_blocklist else []) + list(cfg.block_patterns)
        self._res = [re.compile(p, re.I) for p in pats]
        self._include_svg = cfg.include_svg

    def reject(self, url: str) -> Optional[str]:
        path = urlsplit(url).path.lower()
        if path.endswith((".ico", ".cur")):
            return "icon-file"
        if path.endswith(".svg") and not self._include_svg:
            return "svg-disabled"
        for r in self._res:
            if r.search(url):
                return f"blocklist:{r.pattern[:28]}"
        return None


def check_dimensions(width: int, height: int, nbytes: int, cfg: CrawlConfig) -> Optional[str]:
    """Post-download check using the *real* pixel size of the file."""
    if width < cfg.min_width or height < cfg.min_height:
        return f"small:{width}x{height}"
    if nbytes < cfg.min_bytes:
        return f"small-bytes:{nbytes}"
    if cfg.max_aspect_ratio and max(width, height) / max(1, min(width, height)) > cfg.max_aspect_ratio:
        return f"aspect:{width}x{height}"
    return None
