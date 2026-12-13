"""Pull image URLs, page links and a 'next page' link out of HTML + CSS."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from .config import CrawlConfig
from .models import Candidate
from .utils import canon_url

IMG_EXT_RE = re.compile(
    r"\.(?:jpe?g|png|gif|webp|avif|bmp|tiff?|svg|jfif|heic|heif)(?:$|[?#])", re.I)
SKIP_LINK_EXT = re.compile(
    r"\.(?:pdf|zip|rar|7z|gz|tar|mp[34]|avi|mkv|mov|webm|exe|apk|dmg|iso|docx?|xlsx?|pptx?"
    r"|css|js|json|xml|rss)(?:$|[?#])", re.I)

LAZY_ATTRS = (
    "data-src", "data-original", "data-lazy-src", "data-lazy", "data-url", "data-hi-res-src",
    "data-full", "data-full-src", "data-large", "data-large-src", "data-image", "data-img",
    "data-bg", "data-background", "data-orig-file", "data-zoom-src", "data-echo",
    "data-flickity-lazyload", "data-pin-media", "data-src-retina", "data-lazyload",
)
SRCSET_ATTRS = ("srcset", "data-srcset", "data-lazy-srcset")
META_KEYS = {
    "og:image", "og:image:url", "og:image:secure_url", "twitter:image",
    "twitter:image:src", "image",
}

CSS_COMMENT = re.compile(r"/\*.*?\*/", re.S)
CSS_URL_RE = re.compile(r"""url\(\s*(['"]?)(.*?)\1\s*\)""", re.I | re.S)
CSS_DECL_RE = re.compile(
    r"(?<![\w])(?:-webkit-)?(background(?:-image)?|border-image(?:-source)?|"
    r"list-style-image|mask(?:-image)?|content)\s*:\s*([^;{}]+)", re.I)

NEXT_TEXT_RE = re.compile(
    r"^\s*(?:(?:next(?:\s*page)?|older(?:\s*posts?)?|अगला|आगे)\s*[›»→>]*|[›»→>]+)\s*$", re.I)
NEXT_CLASSES = {"next", "next-page", "pagination-next", "nextpostslink", "page-next", "pager-next"}


@dataclass
class ExtractResult:
    candidates: list[Candidate] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    next_url: Optional[str] = None


# ------------------------------------------------------------------ helpers
def parse_srcset(value: str) -> list[tuple[str, float]]:
    """Spec-style srcset parser (survives commas inside URLs, e.g. Cloudinary)."""
    out: list[tuple[str, float]] = []
    pos, n = 0, len(value)
    while pos < n:
        while pos < n and (value[pos].isspace() or value[pos] == ","):
            pos += 1
        if pos >= n:
            break
        start = pos
        while pos < n and not value[pos].isspace():
            pos += 1
        url = value[start:pos]
        desc = ""
        if url.endswith(","):
            url = url.rstrip(",")
        else:
            dstart = pos
            while pos < n and value[pos] != ",":
                pos += 1
            desc = value[dstart:pos].strip()
        weight = 1.0
        m = re.match(r"([\d.]+)\s*[wx]", desc, re.I)
        if m:
            try:
                weight = float(m.group(1))
            except ValueError:
                pass
        if url:
            out.append((url, weight))
    return out


def best_srcset(value: str) -> Optional[str]:
    items = parse_srcset(value)
    return max(items, key=lambda t: t[1])[0] if items else None


def css_urls(css: str) -> list[str]:
    """url(...) / image-set(...) values inside background-like CSS declarations."""
    if not css:
        return []
    css = CSS_COMMENT.sub("", css)
    out: list[str] = []
    for m in CSS_DECL_RE.finditer(css):
        value = m.group(2)
        out += [u.strip() for _q, u in CSS_URL_RE.findall(value)]
        if "image-set(" in value.lower():
            out += re.findall(r"""["']([^"']+)["']""", value)
    return [u for u in out if u]


def _int(v) -> int:
    try:
        return int(re.sub(r"[^\d]", "", str(v)) or 0)
    except ValueError:
        return 0


def _rels(tag) -> list[str]:
    r = tag.get("rel") or []
    if isinstance(r, str):
        r = r.split()
    return [x.lower() for x in r]


# --------------------------------------------------------------------- main
def extract_page(
    html: str,
    page_url: str,
    cfg: CrawlConfig,
    fetch_css: Optional[Callable[[str], str]] = None,
) -> ExtractResult:
    soup = BeautifulSoup(html or "", "html.parser")
    base = page_url
    bt = soup.find("base", href=True)
    if bt:
        base = urljoin(page_url, bt["href"])

    cands: dict[str, Candidate] = {}

    def add(raw, source: str) -> None:
        if not raw or not isinstance(raw, str):
            return
        raw = raw.strip()
        if not raw or raw.startswith(("data:", "javascript:", "blob:", "about:", "#", "mailto:")):
            return
        try:
            url = canon_url(urljoin(base, raw))
        except ValueError:
            return
        if url.lower().startswith(("http://", "https://")) and url not in cands:
            cands[url] = Candidate(url=url, page_url=page_url, source=source)

    # <img> incl. lazy-load attributes and srcset ----------------------------
    for img in soup.find_all("img"):
        w, h = _int(img.get("width")), _int(img.get("height"))
        if w and h and w <= 3 and h <= 3:      # declared 1x1 tracking pixel
            continue
        got_srcset = False
        for a in SRCSET_ATTRS:
            if img.get(a):
                best = best_srcset(img[a])
                if best:
                    add(best, "srcset")
                    got_srcset = True
        if not got_srcset:          # src is just the low-res fallback when srcset exists
            add(img.get("src"), "img")
        for a in LAZY_ATTRS:
            add(img.get(a), "img-lazy")
        for k, v in img.attrs.items():          # unknown data-* attrs that look like images
            if (k.startswith("data-") and k not in LAZY_ATTRS and k not in SRCSET_ATTRS
                    and isinstance(v, str) and " " not in v.strip() and IMG_EXT_RE.search(v)):
                add(v, "img-lazy")

    # <picture><source srcset> ----------------------------------------------
    for src in soup.find_all("source"):
        if src.parent is None or src.parent.name != "picture":
            continue
        for a in SRCSET_ATTRS:
            if src.get(a):
                add(best_srcset(src[a]), "picture")
        add(src.get("src"), "picture")

    for v in soup.find_all("video", poster=True):
        add(v["poster"], "poster")

    # og:image / twitter:image ------------------------------------------------
    if cfg.meta_images:
        for m in soup.find_all("meta"):
            key = (m.get("property") or m.get("name") or m.get("itemprop") or "").lower()
            if key in META_KEYS:
                add(m.get("content"), "meta")
        for lk in soup.find_all("link", href=True):
            if "image_src" in _rels(lk):
                add(lk["href"], "meta")

    # <a> : full-size image links + crawlable page links ----------------------
    links: list[str] = []
    seen_links: set[str] = set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
            continue
        full = canon_url(urljoin(base, href))
        if not full.lower().startswith(("http://", "https://")):
            continue
        if IMG_EXT_RE.search(full):
            if cfg.follow_image_links:
                add(full, "link")
            continue
        if SKIP_LINK_EXT.search(full) or full in seen_links:
            continue
        seen_links.add(full)
        links.append(full)

    # CSS backgrounds: inline style, <style>, linked stylesheets ---------------
    if cfg.css_backgrounds:
        for el in soup.find_all(style=True):
            for u in css_urls(el["style"]):
                add(u, "css-inline")
        for st in soup.find_all("style"):
            for u in css_urls(st.string or st.get_text()):
                add(u, "css")
        if fetch_css is not None:
            n = 0
            for lk in soup.find_all("link", href=True):
                if "stylesheet" not in _rels(lk):
                    continue
                if n >= 15:
                    break
                n += 1
                css_url = canon_url(urljoin(base, lk["href"]))
                for u in css_urls(fetch_css(css_url)):
                    if not u.startswith("data:"):
                        add(urljoin(css_url, u), "css")

    return ExtractResult(list(cands.values()), links, _find_next(soup, base))


def _find_next(soup: BeautifulSoup, base: str) -> Optional[str]:
    for t in soup.find_all(["link", "a"], href=True):
        if "next" in _rels(t):
            return canon_url(urljoin(base, t["href"]))
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("#", "javascript:")):
            continue
        text = a.get_text(" ", strip=True)
        label = a.get("aria-label") or a.get("title") or ""
        classes = {c.lower() for c in (a.get("class") or [])}
        pclasses = {c.lower() for c in ((a.parent.get("class") or []) if a.parent else [])}
        if "disabled" in classes | pclasses:
            continue
        if (NEXT_TEXT_RE.match(text) or NEXT_TEXT_RE.match(label)
                or classes & NEXT_CLASSES or pclasses & NEXT_CLASSES):
            return canon_url(urljoin(base, href))
    return None
