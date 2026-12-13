"""Playwright-based fetcher for JavaScript-rendered / paginated galleries.

Per page it: renders -> scrolls (lazy loading / infinite scroll) -> clicks
"Load more" until exhausted -> yields a snapshot -> clicks "Next" -> repeats.
Each snapshot carries the rendered DOM plus images only a browser can see
(computed CSS backgrounds, <img>.currentSrc + natural size, network requests).
"""
from __future__ import annotations

import hashlib
import os
import re
import threading
from typing import Callable, Iterator, Optional
from urllib.parse import urlsplit

from .config import DEFAULT_UA, CrawlConfig
from .models import Candidate, PageSnapshot

try:  # optional dependency
    from playwright.sync_api import TimeoutError as PWTimeout
    from playwright.sync_api import sync_playwright
    PLAYWRIGHT_OK = True
except Exception:  # pragma: no cover
    PLAYWRIGHT_OK = False
    PWTimeout = Exception  # type: ignore

LOAD_MORE_RE = re.compile(
    r"^\s*(?:load|show|view|see|get)\s+more|more\s+(?:results|photos|images|pictures|items|posts)"
    r"|^\s*more\s*$|और\s*(?:देखें|दिखाएं|दिखाएँ)", re.I)
NEXT_RE = re.compile(
    r"^\s*(?:(?:next(?:\s*page)?|older(?:\s*posts?)?|अगला|आगे)\s*[›»→>]*|[›»→>]+)\s*$", re.I)
NEXT_SELECTORS = [
    'a[rel~="next"]', 'a[aria-label*="next" i]', 'button[aria-label*="next" i]',
    'li.next:not(.disabled) a', 'a.next:not(.disabled)', 'a.nextpostslink',
    '.pagination .next:not(.disabled) a', 'a.page-next', 'a[class*="pagination-next" i]',
    'button.next',
]

JS_COLLECT = """() => {
  const abs = u => { try { return new URL(u, document.baseURI).href } catch (e) { return null } };
  const out = {imgs: [], bgs: []};
  document.querySelectorAll('img').forEach(i => {
    const u = i.currentSrc || i.src;
    if (u) out.imgs.push({url: abs(u), w: i.naturalWidth || 0, h: i.naturalHeight || 0});
  });
  const re = /url\\((['"]?)(.*?)\\1\\)/g;
  const grab = v => { if (!v || v === 'none') return; let m; re.lastIndex = 0;
    while ((m = re.exec(v))) { const a = abs(m[2]); if (a) out.bgs.push(a); } };
  document.querySelectorAll('*').forEach(el => {
    grab(getComputedStyle(el).backgroundImage);
    for (const ps of ['::before', '::after']) {
      const cs = getComputedStyle(el, ps);
      if (cs.content && cs.content !== 'none' && cs.content !== 'normal') grab(cs.backgroundImage);
    }
  });
  return out;
}"""
JS_FINGERPRINT = "() => [document.documentElement.scrollHeight, document.images.length]"
JS_SIGNATURE = ("() => location.href + '#' + Array.from(document.images).slice(0, 40)"
                ".map(i => i.currentSrc || i.src).join('|')")


def playwright_available() -> bool:
    return PLAYWRIGHT_OK


class BrowserFetcher:
    def __init__(self, cfg: CrawlConfig, session, stop: threading.Event,
                 emit: Callable[[str, str], None]):
        if not PLAYWRIGHT_OK:
            raise RuntimeError(
                "Playwright is not installed. Run:  pip install -r requirements-browser.txt  "
                "&&  python -m playwright install chromium")
        self.cfg, self.session, self.stop, self.emit = cfg, session, stop, emit
        self._pw = self._browser = self._ctx = None
        self._cookie_origins: set[str] = set()

    # ------------------------------------------------------------ lifecycle
    def start(self) -> None:
        cfg = self.cfg
        self._pw = sync_playwright().start()
        args: list[str] = []
        if cfg.browser_no_sandbox or (hasattr(os, "geteuid") and os.geteuid() == 0):
            args += ["--no-sandbox", "--disable-dev-shm-usage"]   # root / proot / Docker
        kw: dict = {"headless": cfg.headless, "args": args}
        if cfg.browser_path:
            kw["executable_path"] = cfg.browser_path
        if cfg.proxy:
            kw["proxy"] = {"server": cfg.proxy}
        try:
            self._browser = self._pw.chromium.launch(**kw)
        except Exception as exc:
            self.close()
            raise RuntimeError(
                f"Could not launch Chromium: {str(exc).splitlines()[0][:200]}. "
                "Try: python -m playwright install chromium   (or set browser_path)") from exc
        extra = {}
        for line in cfg.headers:
            if ":" in line:
                k, v = line.split(":", 1)
                if k.strip().lower() not in ("user-agent", "cookie"):
                    extra[k.strip()] = v.strip()
        self._ctx = self._browser.new_context(
            user_agent=cfg.user_agent or DEFAULT_UA,
            viewport={"width": cfg.viewport_w, "height": cfg.viewport_h},
            ignore_https_errors=not cfg.verify_ssl,
            extra_http_headers=extra or None,
            locale="en-US",
        )
        self._ctx.route("**/*", self._route)

    def close(self) -> None:
        for obj, meth in ((self._ctx, "close"), (self._browser, "close"), (self._pw, "stop")):
            try:
                if obj:
                    getattr(obj, meth)()
            except Exception:
                pass
        self._ctx = self._browser = self._pw = None

    @staticmethod
    def _route(route) -> None:
        try:
            if route.request.resource_type in ("font", "media"):
                route.abort()
            else:
                route.continue_()
        except Exception:
            pass

    def _apply_cookies(self, url: str) -> None:
        """Pass user-supplied cookies ('a=b; c=d') to the browser context."""
        sp = urlsplit(url)
        origin = f"{sp.scheme}://{sp.netloc}"
        if not self.cfg.cookies or origin in self._cookie_origins:
            return
        self._cookie_origins.add(origin)
        jar = []
        for part in self.cfg.cookies.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                jar.append({"name": k.strip(), "value": v.strip(), "url": origin})
        if jar:
            try:
                self._ctx.add_cookies(jar)
            except Exception:
                pass

    def _sync_cookies_to_session(self) -> None:
        """Browser cookies -> requests session, so image downloads get the same login/consent."""
        try:
            for c in self._ctx.cookies():
                self.session.cookies.set(c["name"], c["value"],
                                         domain=c.get("domain") or None, path=c.get("path") or "/")
        except Exception:
            pass

    # ------------------------------------------------------------- snapshots
    def snapshots(self, url: str) -> Iterator[PageSnapshot]:
        cfg = self.cfg
        self._apply_cookies(url)
        page = self._ctx.new_page()
        page.set_default_timeout(cfg.nav_timeout_ms)
        requested: dict[str, str] = {}
        if cfg.capture_network:
            page.on("request", lambda r: requested.__setitem__(r.url, r.resource_type)
                    if r.resource_type == "image" else None)
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=cfg.nav_timeout_ms)
            self._settle(page)
            seen_sigs: set[str] = set()
            step = 0
            while not self.stop.is_set():
                self._auto_scroll(page)
                clicks = self._click_load_more(page)
                if clicks:
                    self.emit("info", f"  load-more clicked {clicks}x")
                yield self._snapshot(page, requested, step)
                if not cfg.follow_pagination or step >= cfg.max_next:
                    break
                sig = self._signature(page)
                seen_sigs.add(sig)
                if not self._go_next(page, seen_sigs):
                    break
                step += 1
                self.emit("info", f"  next page -> {page.url}")
        finally:
            try:
                page.close()
            except Exception:
                pass

    def _snapshot(self, page, requested: dict[str, str], step: int) -> PageSnapshot:
        cur = page.url
        self._sync_cookies_to_session()
        extra: dict[str, Candidate] = {}
        try:
            data = page.evaluate(JS_COLLECT)
        except Exception as exc:
            self.emit("warn", f"DOM scan failed: {str(exc)[:80]}")
            data = {"imgs": [], "bgs": []}
        for i in data.get("imgs", []):
            if i.get("url"):
                extra[i["url"]] = Candidate(i["url"], cur, "dom-img", i.get("w", 0), i.get("h", 0))
        for u in data.get("bgs", []):
            extra.setdefault(u, Candidate(u, cur, "css-computed"))
        for u in requested:
            extra.setdefault(u, Candidate(u, cur, "network"))
        return PageSnapshot(url=cur, html=page.content(), static=False,
                            extra=list(extra.values()), step=step)

    # --------------------------------------------------------------- helpers
    def _settle(self, page, timeout: Optional[int] = None) -> None:
        try:
            page.wait_for_load_state("networkidle", timeout=timeout or self.cfg.settle_timeout_ms)
        except PWTimeout:
            pass
        except Exception:
            pass

    def _auto_scroll(self, page, max_steps: Optional[int] = None) -> None:
        """Scroll in viewport-sized steps so IntersectionObserver lazy-loaders fire."""
        cfg = self.cfg
        if not cfg.auto_scroll:
            return
        try:
            vh = page.evaluate("() => window.innerHeight") or cfg.viewport_h
            pos, stable = 0, 0
            for _ in range(max_steps or cfg.max_scrolls):
                if self.stop.is_set():
                    return
                height = page.evaluate("() => document.documentElement.scrollHeight")
                if pos + vh >= height:
                    page.evaluate("y => window.scrollTo(0, y)", height)
                    page.wait_for_timeout(cfg.scroll_pause_ms)
                    new_h = page.evaluate("() => document.documentElement.scrollHeight")
                    if new_h <= height:
                        stable += 1
                        if stable >= 2:
                            break
                    else:
                        stable = 0
                    pos = height
                else:
                    pos += int(vh * 0.85)
                    page.evaluate("y => window.scrollTo(0, y)", pos)
                    page.wait_for_timeout(max(80, cfg.scroll_pause_ms // 2))
        except Exception as exc:
            self.emit("warn", f"scroll error: {str(exc)[:80]}")

    @staticmethod
    def _usable(loc) -> bool:
        try:
            if loc.count() == 0:
                return False
            first = loc.first
            if not first.is_visible() or not first.is_enabled():
                return False
            if (first.get_attribute("aria-disabled") or "").lower() == "true":
                return False
            return "disabled" not in (first.get_attribute("class") or "").lower()
        except Exception:
            return False

    def _find_load_more(self, page):
        cfg = self.cfg
        if cfg.load_more_selector:
            loc = page.locator(cfg.load_more_selector)
            return loc if self._usable(loc) else None
        if not cfg.auto_buttons:
            return None
        for role in ("button", "link"):
            loc = page.get_by_role(role, name=LOAD_MORE_RE)
            if self._usable(loc):
                return loc
        loc = page.locator("[class*='load-more' i], [class*='loadmore' i], "
                           "[id*='load-more' i], [id*='loadmore' i]")
        return loc if self._usable(loc) else None

    def _click_load_more(self, page) -> int:
        cfg, clicks, no_change = self.cfg, 0, 0
        while clicks < cfg.max_clicks and not self.stop.is_set():
            loc = self._find_load_more(page)
            if loc is None:
                break
            before = tuple(page.evaluate(JS_FINGERPRINT))
            try:
                loc.first.scroll_into_view_if_needed(timeout=2000)
                loc.first.click(timeout=3000)
            except Exception:
                break
            clicks += 1
            page.wait_for_timeout(cfg.click_pause_ms)
            self._settle(page, 3000)
            self._auto_scroll(page, max_steps=12)
            if tuple(page.evaluate(JS_FINGERPRINT)) == before:
                no_change += 1
                if no_change >= 2:
                    break
            else:
                no_change = 0
        return clicks

    def _find_next(self, page):
        cfg = self.cfg
        if cfg.next_selector:
            loc = page.locator(cfg.next_selector)
            return loc if self._usable(loc) else None
        for sel in NEXT_SELECTORS:
            loc = page.locator(sel)
            if self._usable(loc):
                return loc
        if cfg.auto_buttons:
            for role in ("link", "button"):
                loc = page.get_by_role(role, name=NEXT_RE)
                if self._usable(loc):
                    return loc
        return None

    @staticmethod
    def _signature(page) -> str:
        try:
            return hashlib.md5(page.evaluate(JS_SIGNATURE).encode("utf-8", "ignore")).hexdigest()
        except Exception:
            return ""

    def _go_next(self, page, seen_sigs: set[str]) -> bool:
        loc = self._find_next(page)
        if loc is None:
            return False
        old_url, old_sig = page.url, self._signature(page)
        try:
            loc.first.scroll_into_view_if_needed(timeout=2000)
            loc.first.click(timeout=4000)
        except Exception:
            return False
        for _ in range(25):                       # wait up to ~7.5 s for URL / DOM change
            page.wait_for_timeout(300)
            if page.url != old_url or self._signature(page) != old_sig:
                break
        else:
            return False
        self._settle(page)
        new_sig = self._signature(page)
        if new_sig in seen_sigs:                  # loop guard (e.g. last page links to itself)
            return False
        return True
