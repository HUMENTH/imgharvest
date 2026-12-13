"""Orchestrates: fetch pages -> extract -> download images in a thread pool."""
from __future__ import annotations

import random
import re
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional
from urllib.parse import urlsplit

from .browser import BrowserFetcher, playwright_available
from .config import CrawlConfig
from .dedupe import DedupeIndex
from .extractor import extract_page
from .log import DownloadLog
from .models import Candidate, PageSnapshot, Stats
from .net import FetchError, decode_html, get_with_retry, make_session
from .pipeline import Pipeline
from .robots import RobotsCache
from .utils import canon_url, host_of, human_bytes

Emit = Callable[[str, str], None]


def _base_host(host: str) -> str:
    return host[4:] if host.startswith("www.") else host


class StaticFetcher:
    """Plain HTTP fetch (fast, works everywhere incl. Termux)."""

    def __init__(self, cfg: CrawlConfig, session, stop: threading.Event, emit: Emit):
        self.cfg, self.session, self.stop, self.emit = cfg, session, stop, emit

    def snapshots(self, url: str) -> Iterator[PageSnapshot]:
        def on_retry(n, total, delay, err):
            self.emit("warn", f"RETRY page {n}/{total} in {delay:.1f}s ({err})")

        res = get_with_retry(
            self.session, url, self.cfg,
            accept="text/html,application/xhtml+xml,*/*;q=0.8",
            max_bytes=25 * 1024 * 1024, stop=self.stop, on_retry=on_retry)
        if res.content_type.startswith("image/"):       # user passed a direct image URL
            yield PageSnapshot(url=res.url, static=True,
                               extra=[Candidate(res.url, url, "direct")])
            return
        yield PageSnapshot(url=res.url, static=True,
                           html=decode_html(res.content, res.headers.get("Content-Type", "")))


class Crawler:
    def __init__(self, cfg: CrawlConfig, emit: Optional[Emit] = None,
                 stop: Optional[threading.Event] = None):
        self.cfg = cfg.normalized()
        self.emit: Emit = emit or (lambda level, msg: None)
        self.stop = stop or threading.Event()
        self.stats = Stats()
        self.out_root = Path(self.cfg.out_dir).resolve()
        self._browser: Optional[BrowserFetcher] = None
        self._browser_failed = False
        self._css_cache: dict[str, str] = {}
        self._allowed_bases: set[str] = set()

    # ------------------------------------------------------------------ run
    def run(self) -> dict:
        cfg, t0 = self.cfg, time.time()
        self.out_root.mkdir(parents=True, exist_ok=True)
        self.session = make_session(cfg)
        self.log = DownloadLog(self.out_root, cfg)
        self.dedupe = DedupeIndex(cfg)
        known = self.dedupe.load(self.log.records(), self.out_root)
        self.robots = RobotsCache(self.session, cfg)
        self.pipeline = Pipeline(cfg, self.session, self.log, self.dedupe, self.stats,
                                 self.stop, self.emit, self.out_root)
        self.static = StaticFetcher(cfg, self.session, self.stop, self.emit)
        self.pool = ThreadPoolExecutor(max_workers=cfg.workers, thread_name_prefix="dl")

        seeds = cfg.seed_urls()
        self._allowed_bases = {_base_host(host_of(s)) for s in seeds}
        self.emit("info", f"Output: {self.out_root}  | mode={cfg.mode} | workers={cfg.workers}")
        if self.log.records():
            self.emit("info", f"Resuming: {len(self.log.records())} URLs in log "
                              f"({known} images already on disk)")
        try:
            self._crawl(seeds)
        finally:
            self.pool.shutdown(wait=True, cancel_futures=self.stop.is_set())
            self.log.flush()
            if self._browser:
                self._browser.close()
            self.session.close()
        return self._summary(time.time() - t0)

    def _summary(self, elapsed: float) -> dict:
        s = self.stats.as_dict()
        summary = dict(s)
        summary.update(
            files_kept=s["downloaded"] - s["replaced"],
            elapsed_s=round(elapsed, 1),
            out_dir=str(self.out_root),
            log_json=str(self.log.json_path or ""),
            log_csv=str(self.log.csv_path or ""),
            stopped=self.stop.is_set(),
        )
        self.emit("info",
                  f"DONE pages={s['pages']} found={s['found']} downloaded={s['downloaded']} "
                  f"(kept {summary['files_kept']}) dup={s['duplicates']} filtered={s['filtered']} "
                  f"failed={s['failed']} skipped={s['skipped']} size={human_bytes(s['bytes'])} "
                  f"in {summary['elapsed_s']}s")
        return summary

    # ---------------------------------------------------------------- crawl
    def _crawl(self, seeds: list[str]) -> None:
        cfg = self.cfg
        queue: deque[tuple[str, int]] = deque((s, 0) for s in seeds)
        visited: set[str] = set()
        pages = 0
        while queue and pages < cfg.max_pages and not self.stop.is_set():
            url, depth = queue.popleft()
            key = canon_url(url)
            if key in visited:
                continue
            visited.add(key)
            if not self.robots.allowed(url):
                self.emit("warn", f"robots.txt disallows {url} (use respect_robots=false to override)")
                continue
            pages += 1
            self.stats.inc("pages")
            self.emit("info", f"[{pages}/{cfg.max_pages}] {url}  (depth {depth})")
            try:
                self._visit(url, depth, queue, visited)
            except Exception as exc:
                self.emit("error", f"Page failed: {url} -> {exc}")
            if cfg.delay and queue and not self.stop.is_set():
                self.stop.wait(cfg.delay * random.uniform(0.7, 1.3))

    def _visit(self, url: str, depth: int, queue: deque, visited: set) -> None:
        cfg, n = self.cfg, 0
        if cfg.mode in ("static", "auto"):
            try:
                n = self._consume(self.static.snapshots(url), url, depth, queue, visited)
            except FetchError as exc:
                self.emit("warn", f"static fetch failed: {exc}")
        want_browser = cfg.mode == "browser" or (cfg.mode == "auto" and n < cfg.auto_min_images)
        if want_browser and not self.stop.is_set():
            browser = self._get_browser()
            if browser is not None:
                if cfg.mode == "auto":
                    self.emit("info", f"  only {n} images in static HTML -> rendering with browser")
                self._consume(browser.snapshots(url), url, depth, queue, visited)
            elif cfg.mode == "browser":
                raise RuntimeError("browser mode requested but the browser is unavailable")

    def _get_browser(self) -> Optional[BrowserFetcher]:
        if self._browser is not None:
            return self._browser
        if self._browser_failed:
            return None
        if not playwright_available():
            self._browser_failed = True
            self.emit("warn", "Playwright not installed - static mode only "
                              "(pip install -r requirements-browser.txt)")
            return None
        try:
            b = BrowserFetcher(self.cfg, self.session, self.stop, self.emit)
            b.start()
            self._browser = b
            self.emit("info", "Browser started")
            return b
        except Exception as exc:
            self._browser_failed = True
            self.emit("error", str(exc))
            return None

    # -------------------------------------------------------------- consume
    def _consume(self, snaps: Iterable[PageSnapshot], page_url: str, depth: int,
                 queue: deque, visited: set) -> int:
        cfg, total = self.cfg, 0
        for snap in snaps:
            if self.stop.is_set():
                break
            res = extract_page(snap.html, snap.url, cfg,
                               fetch_css=self._fetch_css if snap.static else None)
            merged: dict[str, Candidate] = {c.url: c for c in snap.extra}   # browser hints win
            for c in res.candidates:
                merged.setdefault(c.url, c)
            for c in merged.values():
                self.pool.submit(self._safe_handle, c)
            total += len(merged)
            self.emit("info", f"  found {len(merged)} image URLs"
                              + (f" (step {snap.step})" if snap.step else ""))

            if depth < cfg.max_depth:
                for link in res.links:
                    if self._link_ok(link) and canon_url(link) not in visited:
                        queue.append((link, depth + 1))
            if (snap.static and cfg.follow_pagination and res.next_url
                    and self._site_ok(res.next_url) and canon_url(res.next_url) not in visited):
                queue.appendleft((res.next_url, depth))   # keep a gallery's pages together
        return total

    def _safe_handle(self, cand: Candidate) -> None:
        try:
            self.pipeline.handle(cand)
        except Exception as exc:
            self.stats.inc("failed")
            self.emit("error", f"internal error on {cand.url[:80]}: {type(exc).__name__}: {exc}")

    def _fetch_css(self, url: str) -> str:
        if url in self._css_cache:
            return self._css_cache[url]
        try:
            res = get_with_retry(self.session, url, self.cfg, accept="text/css,*/*;q=0.1",
                                 max_bytes=2_000_000, stop=self.stop, retries=1)
            text = res.content.decode("utf-8", errors="replace")
        except Exception:
            text = ""
        self._css_cache[url] = text
        return text

    # ---------------------------------------------------------- link policy
    def _site_ok(self, url: str) -> bool:
        if not self.cfg.same_domain:
            return True
        host = _base_host(host_of(url))
        for base in self._allowed_bases:
            if host == base or (self.cfg.include_subdomains and host.endswith("." + base)):
                return True
        return False

    def _link_ok(self, url: str) -> bool:
        cfg = self.cfg
        if not self._site_ok(url):
            return False
        if cfg.follow_pattern and not re.search(cfg.follow_pattern, url):
            return False
        if cfg.exclude_pattern and re.search(cfg.exclude_pattern, url):
            return False
        return True
