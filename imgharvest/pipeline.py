"""Everything that happens to one candidate image URL."""
from __future__ import annotations

import hashlib
import os
import threading
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import requests

from .config import CrawlConfig
from .dedupe import CorruptImage, DedupeIndex, analyze
from .filters import UrlFilter
from .log import DownloadLog
from .models import Candidate, Stats
from .net import FetchError, FetchResult, SkipDownload, get_with_retry
from .utils import human_bytes, stem_from_url

FMT_EXT = {"JPEG": "jpg", "MPO": "jpg", "PNG": "png", "GIF": "gif", "WEBP": "webp",
           "BMP": "bmp", "TIFF": "tiff", "AVIF": "avif", "HEIF": "heic"}
CT_EXT = {"image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png", "image/gif": "gif",
          "image/webp": "webp", "image/avif": "avif", "image/heic": "heic",
          "image/heif": "heif", "image/jxl": "jxl", "image/svg+xml": "svg",
          "image/bmp": "bmp", "image/tiff": "tiff"}
# Formats Pillow may not read: saved as-is ("unverified"), exact-dedupe only.
UNVERIFIED_CT = {"image/avif", "image/heic", "image/heif", "image/jxl"}
ICON_CT = {"image/x-icon", "image/vnd.microsoft.icon"}
ACCEPT_IMG = "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"

Emit = Callable[[str, str], None]


class Pipeline:
    def __init__(self, cfg: CrawlConfig, session: requests.Session, log: DownloadLog,
                 dedupe: DedupeIndex, stats: Stats, stop: threading.Event,
                 emit: Emit, root: Path):
        self.cfg, self.session, self.log = cfg, session, log
        self.dedupe, self.stats, self.stop, self.emit = dedupe, stats, stop, emit
        self.root = root
        self.img_dir = root / "images"
        self.img_dir.mkdir(parents=True, exist_ok=True)
        self.url_filter = UrlFilter(cfg)
        self._seen: set[str] = set()
        self._seen_lock = threading.Lock()
        self._dd_lock = threading.Lock()

    # ----------------------------------------------------------- entrypoint
    def handle(self, cand: Candidate) -> None:
        cfg, url = self.cfg, cand.url
        if self.stop.is_set():
            return
        with self._seen_lock:
            if url in self._seen:
                return
            self._seen.add(url)
        self.stats.inc("found")

        old = self.log.get(url)
        if old and self._should_skip(old):
            self.stats.inc("skipped")
            self.emit("debug", f"SKIP (in log: {old.get('status')}) {url}")
            return

        reason = self.url_filter.reject(url)
        if reason:
            self.stats.inc("filtered")
            self.emit("debug", f"FILTER {reason} {url}")
            return
        if (cand.hint_w and cand.hint_h
                and (cand.hint_w < cfg.min_width or cand.hint_h < cfg.min_height)):
            self.stats.inc("filtered")
            self.emit("debug", f"FILTER browser-size {cand.hint_w}x{cand.hint_h} {url}")
            return

        def on_retry(n: int, total: int, delay: float, err: str) -> None:
            self.emit("warn", f"RETRY {n}/{total} in {delay:.1f}s ({err}) {url[:90]}")

        try:
            res = get_with_retry(
                self.session, url, cfg, referer=cand.page_url, accept=ACCEPT_IMG,
                max_bytes=cfg.max_bytes, precheck=self._precheck, stop=self.stop,
                on_retry=on_retry)
        except SkipDownload as exc:
            self._record(cand, "filtered", reason=exc.reason)
            return
        except FetchError as exc:
            if str(exc) == "stopped":
                return
            self._record(cand, "failed", reason=str(exc), attempts=exc.attempts)
            return
        except Exception as exc:  # never let one URL kill the worker
            self._record(cand, "failed", reason=f"{type(exc).__name__}: {exc}"[:150])
            return

        try:
            self._store(cand, res)
        except CorruptImage as exc:
            self._record(cand, "failed", reason=f"corrupt-image: {exc}", attempts=res.attempts)
        except OSError as exc:
            self._record(cand, "failed", reason=f"disk-error: {exc}"[:150], attempts=res.attempts)

    # ------------------------------------------------------------- internals
    def _should_skip(self, rec: dict) -> bool:
        st = rec.get("status")
        if st == "downloaded":
            f = rec.get("file")
            return bool(f) and (self.root / f).exists()   # file deleted => fetch again
        if st in ("duplicate", "replaced"):
            return True
        if st == "filtered":
            return not self.cfg.retry_filtered
        if st == "failed":
            return not self.cfg.retry_failed
        return False

    def _precheck(self, resp: requests.Response, ctype: str) -> None:
        if ctype in ICON_CT:
            raise SkipDownload("icon-file")
        if (ctype and not ctype.startswith("image/")
                and ctype not in ("application/octet-stream", "binary/octet-stream")):
            raise SkipDownload(f"not-image:{ctype}")
        clen = resp.headers.get("Content-Length", "")
        if (clen.isdigit() and ctype != "image/svg+xml"
                and not resp.headers.get("Content-Encoding")
                and int(clen) < self.cfg.min_bytes):
            raise SkipDownload(f"small-bytes:{clen}")

    def _make_rec(self, cand: Candidate, status: str, res: FetchResult | None = None, **kw) -> dict:
        rec = {
            "url": cand.url, "status": status, "reason": "", "file": "",
            "width": 0, "height": 0, "bytes": len(res.content) if res else 0,
            "content_type": res.content_type if res else "", "sha256": "", "phash": "",
            "duplicate_of": "", "replaced_by": "", "source": cand.source,
            "page_url": cand.page_url, "attempts": res.attempts if res else 1,
        }
        rec.update(kw)
        return rec

    def _record(self, cand: Candidate, status: str, res: FetchResult | None = None, **kw) -> None:
        rec = self._make_rec(cand, status, res, **kw)
        self.log.add(rec)
        key = {"duplicate": "duplicates"}.get(status, status)
        self.stats.inc(key)
        tag = {"filtered": "FILTER", "failed": "FAIL", "duplicate": "DUP"}.get(status, status.upper())
        lvl = "error" if status == "failed" else "info"
        self.emit(lvl, f"{tag} {rec['reason']} {cand.url[:100]}")

    def _store(self, cand: Candidate, res: FetchResult) -> None:
        cfg, url, data, ctype = self.cfg, cand.url, res.content, res.content_type
        sha = hashlib.sha256(data).hexdigest()
        svg_like = ctype == "image/svg+xml" or urlsplit(url).path.lower().endswith(".svg")
        common = dict(sha256=sha)

        if svg_like:
            if not cfg.include_svg:
                return self._record(cand, "filtered", res, reason="svg-disabled", **common)
            info = None
        else:
            info = analyze(data, cfg)

        if info is not None:
            common.update(width=info.width, height=info.height, phash=info.phash)
            if info.reject:
                return self._record(cand, "filtered", res, reason=info.reject, **common)
            ext = FMT_EXT.get(info.fmt, (info.fmt or "img").lower())
            w, h, ph, note = info.width, info.height, info.phash, ""
        else:  # Pillow can't read it
            if not svg_like and ctype not in UNVERIFIED_CT:
                return self._record(cand, "failed", res, reason="not-an-image", **common)
            if not svg_like and len(data) < cfg.min_bytes:
                return self._record(cand, "filtered", res, reason=f"small-bytes:{len(data)}", **common)
            ext = CT_EXT.get(ctype, "svg" if svg_like else "bin")
            w = h = 0
            ph, note = "", "unverified-format"

        with self._dd_lock:   # check + register + write must be atomic across threads
            dec = self.dedupe.check(sha, ph, w * h)
            if dec.action == "duplicate":
                why = "exact" if dec.exact else f"similar(d={dec.distance})"
                return self._record(cand, "duplicate", res, reason=why,
                                    duplicate_of=(dec.of or {}).get("file", ""), **common)

            name = f"{stem_from_url(url)}_{sha[:8]}.{ext}"
            path = self.img_dir / name
            tmp = path.with_name(path.name + ".part")
            tmp.write_bytes(data)
            os.replace(tmp, path)

            rec = self._make_rec(cand, "downloaded", res, file=f"images/{name}",
                                 reason=note, **common)
            rec.update(width=w, height=h, phash=ph)
            self.dedupe.register(rec)

            if dec.action == "replace" and dec.of is not None:
                old = dec.of
                try:
                    (self.root / old["file"]).unlink()
                except OSError:
                    pass
                old["status"], old["replaced_by"] = "replaced", rec["file"]
                self.dedupe.unregister(old)
                self.log.touch()
                self.stats.inc("replaced")
                self.emit("info", f"REPLACED lower-res {old['file']} -> {name}")
            self.log.add(rec)

        self.stats.inc("downloaded")
        self.stats.inc("bytes", len(data))
        dims = f"{w}x{h}" if w else "?"
        self.emit("info", f"OK {name} {dims} {human_bytes(len(data))}")
