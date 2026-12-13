from __future__ import annotations

import threading
from dataclasses import dataclass, field


@dataclass
class Candidate:
    """An image URL found somewhere on a page."""

    url: str
    page_url: str = ""
    source: str = "img"  # img, srcset, picture, link, meta, css, css-inline, css-computed, network, dom-img
    hint_w: int = 0  # natural size, if a real browser already knows it
    hint_h: int = 0


@dataclass
class PageSnapshot:
    """HTML (static or browser-rendered DOM) plus extra candidates the browser found."""

    url: str
    html: str = ""
    static: bool = True
    extra: list[Candidate] = field(default_factory=list)
    step: int = 0


class Stats:
    KEYS = (
        "pages", "found", "downloaded", "duplicates", "filtered",
        "failed", "skipped", "replaced", "bytes",
    )

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._d = {k: 0 for k in self.KEYS}

    def inc(self, key: str, n: int = 1) -> None:
        with self._lock:
            self._d[key] = self._d.get(key, 0) + n

    def as_dict(self) -> dict:
        with self._lock:
            return dict(self._d)
