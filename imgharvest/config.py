"""One config object used by the CLI, the web UI and the library API."""
from __future__ import annotations

import re
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

from .utils import default_output_root, ensure_scheme, host_of, safe_name

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
MODES = ("auto", "static", "browser")


@dataclass
class CrawlConfig:
    # ---- targets -----------------------------------------------------------
    urls: list[str] = field(default_factory=list)
    url_template: str = ""          # e.g. https://site.com/gallery?page={n}
    template_start: int = 1
    template_end: int = 1
    out_dir: str = ""

    # ---- crawl behaviour ---------------------------------------------------
    mode: str = "auto"              # static | browser | auto (static, fall back to browser)
    auto_min_images: int = 3        # auto mode: switch to browser if static HTML has fewer
    max_depth: int = 0              # 0 = only the given pages (+ pagination)
    max_pages: int = 25
    same_domain: bool = True
    include_subdomains: bool = True
    follow_pattern: str = ""        # regex: only follow links matching
    exclude_pattern: str = ""       # regex: never follow links matching
    follow_pagination: bool = True  # rel=next / "Next" links (static) or clicks (browser)
    respect_robots: bool = True
    delay: float = 0.5              # polite pause between pages (seconds)

    # ---- extraction --------------------------------------------------------
    css_backgrounds: bool = True
    meta_images: bool = True        # og:image, twitter:image ...
    follow_image_links: bool = True  # <a href="big.jpg"><img thumb></a>
    include_svg: bool = False

    # ---- filters -----------------------------------------------------------
    min_width: int = 100
    min_height: int = 100
    min_bytes: int = 2048
    max_bytes: int = 50 * 1024 * 1024
    max_aspect_ratio: float = 0.0   # 0 = off. e.g. 6 drops 1200x100 banners/lines
    builtin_blocklist: bool = True  # favicon/sprite/pixel/tracker URL patterns
    block_patterns: list[str] = field(default_factory=list)

    # ---- de-duplication ----------------------------------------------------
    dedupe_exact: bool = True       # SHA-256
    dedupe_similar: bool = True     # perceptual dHash
    similar_threshold: int = 5      # max Hamming distance (of 64 bits)
    prefer_larger: bool = True      # keep the higher-res version of near-duplicates

    # ---- network / retry ---------------------------------------------------
    workers: int = 8
    timeout: float = 20.0
    retries: int = 4
    backoff_base: float = 1.0
    backoff_max: float = 30.0
    user_agent: str = ""
    headers: list[str] = field(default_factory=list)   # "Name: value"
    cookies: str = ""                                  # "a=b; c=d"
    proxy: str = ""
    verify_ssl: bool = True

    # ---- log / resume ------------------------------------------------------
    log_json: str = "download_log.json"
    log_csv: str = "download_log.csv"
    retry_failed: bool = True
    retry_filtered: bool = False
    flush_every: int = 20

    # ---- browser (Playwright) ---------------------------------------------
    browser_path: str = ""          # use an existing Chromium/Chrome binary
    headless: bool = True
    browser_no_sandbox: bool = False  # auto-enabled when running as root (proot / Docker)
    nav_timeout_ms: int = 30000
    settle_timeout_ms: int = 6000
    auto_scroll: bool = True
    scroll_pause_ms: int = 350
    max_scrolls: int = 80
    load_more_selector: str = ""    # CSS selector; empty = auto-detect "Load more" buttons
    auto_buttons: bool = True
    max_clicks: int = 30
    click_pause_ms: int = 700
    next_selector: str = ""         # CSS selector; empty = auto-detect "Next" links
    max_next: int = 50
    viewport_w: int = 1366
    viewport_h: int = 900
    capture_network: bool = True

    # ------------------------------------------------------------------ API
    def to_dict(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CrawlConfig":
        cfg = cls()
        types = {f.name: f.type.replace(" ", "") for f in fields(cls)}
        for key, value in (data or {}).items():
            if key not in types:
                continue
            typ = types[key]
            try:
                setattr(cfg, key, _coerce(value, typ))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid value for '{key}': {value!r}") from exc
        return cfg

    def seed_urls(self) -> list[str]:
        seeds = [ensure_scheme(u) for u in self.urls if u and u.strip()]
        if self.url_template:
            for n in range(self.template_start, self.template_end + 1):
                seeds.append(ensure_scheme(self.url_template.replace("{n}", str(n))))
        seen, out = set(), []
        for s in seeds:
            if s not in seen:
                seen.add(s)
                out.append(s)
        return out

    def normalized(self) -> "CrawlConfig":
        """Validated + clamped copy. Raises ValueError with a readable message."""
        c = replace(self)
        c.urls = [u.strip() for u in c.urls if u and u.strip()]
        if c.mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        if not c.urls and not c.url_template:
            raise ValueError("Give at least one URL (or a URL template).")
        if c.url_template:
            if "{n}" not in c.url_template:
                raise ValueError("url_template must contain {n}, e.g. https://site/p?page={n}")
            if c.template_end < c.template_start:
                raise ValueError("template_end must be >= template_start")
            if c.template_end - c.template_start > 5000:
                raise ValueError("URL template range too large (max 5000 pages)")
        for name in ("follow_pattern", "exclude_pattern"):
            _check_regex(name, getattr(c, name))
        for p in c.block_patterns:
            _check_regex("block_patterns", p)

        c.workers = _clamp(c.workers, 1, 32)
        c.retries = _clamp(c.retries, 0, 10)
        c.max_depth = _clamp(c.max_depth, 0, 10)
        c.max_pages = max(1, c.max_pages)
        c.similar_threshold = _clamp(c.similar_threshold, 0, 20)
        c.timeout = max(1.0, c.timeout)
        c.backoff_base = max(0.01, c.backoff_base)
        c.backoff_max = max(c.backoff_base, c.backoff_max)
        c.delay = max(0.0, c.delay)
        c.min_width, c.min_height, c.min_bytes = (max(0, c.min_width), max(0, c.min_height), max(0, c.min_bytes))
        c.flush_every = max(1, c.flush_every)

        seeds = c.seed_urls()
        if c.url_template:
            c.max_pages = max(c.max_pages, len(seeds))  # template pages shouldn't be cut off silently
        if not c.out_dir:
            first = host_of(seeds[0]) if seeds else "images"
            c.out_dir = str(default_output_root() / safe_name(first or "images"))
        c.out_dir = str(Path(c.out_dir).expanduser())
        return c


# --------------------------------------------------------------------- utils
def _clamp(v: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(v)))


def _check_regex(name: str, pattern: str) -> None:
    if pattern:
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"Bad regex in {name}: {exc}") from exc


def _coerce(value: Any, typ: str) -> Any:
    if typ == "bool":
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on", "y"}
        return bool(value)
    if typ == "int":
        return 0 if value in ("", None) else int(float(value))
    if typ == "float":
        return 0.0 if value in ("", None) else float(value)
    if typ == "str":
        return "" if value is None else str(value).strip()
    if typ == "list[str]":
        if value is None:
            return []
        if isinstance(value, str):
            value = value.splitlines()
        return [str(v).strip() for v in value if str(v).strip()]
    return value
