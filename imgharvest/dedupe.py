"""Image analysis and duplicate detection.

Exact duplicates : SHA-256 of the bytes.
Near duplicates  : 64-bit difference hash (dHash) + Hamming distance.
Only Pillow is required (no numpy/scipy/imagehash), so it installs cleanly on
Termux/Android as well as Windows and Ubuntu.
"""
from __future__ import annotations

import io
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from PIL import Image, ImageOps, UnidentifiedImageError

from .config import CrawlConfig
from .filters import check_dimensions

RESAMPLE = getattr(getattr(Image, "Resampling", Image), "LANCZOS")


class CorruptImage(Exception):
    pass


@dataclass
class ImageInfo:
    width: int
    height: int
    fmt: str
    phash: str            # 16 hex chars, "" if not computed
    reject: Optional[str]  # filter reason or None


def dhash_hex(im: Image.Image, size: int = 8) -> str:
    try:
        if im.format == "JPEG":
            im.draft("RGB", (size * 16, size * 16))   # fast, low-res JPEG decode
    except Exception:
        pass
    try:
        im = ImageOps.exif_transpose(im)
    except Exception:
        pass
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        rgba = im.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[-1])
        im = bg
    g = im.convert("L").resize((size + 1, size), RESAMPLE)
    px = g.tobytes()
    bits = 0
    for r in range(size):
        row = px[r * (size + 1):(r + 1) * (size + 1)]
        for c in range(size):
            bits = (bits << 1) | (1 if row[c] > row[c + 1] else 0)
    return f"{bits:0{size * size // 4}x}"


def hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def analyze(data: bytes, cfg: CrawlConfig) -> Optional[ImageInfo]:
    """Open image bytes with Pillow.

    Returns None if Pillow cannot identify the format (e.g. AVIF on old Pillow),
    raises CorruptImage if it is recognisable but broken/truncated.
    """
    try:
        im = Image.open(io.BytesIO(data))
    except UnidentifiedImageError:
        return None
    except Exception as exc:
        raise CorruptImage(str(exc)[:100])
    try:
        with im:
            fmt, (w, h) = im.format or "", im.size
            rej = check_dimensions(w, h, len(data), cfg)
            if rej:
                return ImageInfo(w, h, fmt, "", rej)
            if cfg.dedupe_similar:
                ph = dhash_hex(im)
            else:
                im.load()  # still detect truncated files
                ph = ""
            return ImageInfo(w, h, fmt, ph, None)
    except Exception as exc:
        raise CorruptImage(str(exc)[:100])


@dataclass
class Decision:
    action: str                    # new | duplicate | replace
    of: Optional[dict] = None
    exact: bool = False
    distance: int = 0


class DedupeIndex:
    """Not thread-safe by itself; the pipeline holds a lock around check+register."""

    def __init__(self, cfg: CrawlConfig):
        self.cfg = cfg
        self._by_sha: dict[str, dict] = {}
        self._hashes: list[tuple[int, dict]] = []

    def load(self, records: list[dict], root: Path) -> int:
        n = 0
        for rec in records:
            f = rec.get("file")
            if rec.get("status") == "downloaded" and rec.get("sha256") and f and (root / f).exists():
                self.register(rec)
                n += 1
        return n

    def register(self, rec: dict) -> None:
        self._by_sha[rec["sha256"]] = rec
        ph = rec.get("phash")
        if ph:
            self._hashes.append((int(ph, 16), rec))

    def unregister(self, rec: dict) -> None:
        if self._by_sha.get(rec.get("sha256")) is rec:
            del self._by_sha[rec["sha256"]]
        self._hashes = [(h, r) for h, r in self._hashes if r is not rec]

    def check(self, sha: str, phash_hex: str, pixels: int) -> Decision:
        cfg = self.cfg
        if cfg.dedupe_exact and sha in self._by_sha:
            return Decision("duplicate", self._by_sha[sha], exact=True)
        if cfg.dedupe_similar and phash_hex:
            p = int(phash_hex, 16)
            ones = bin(p).count("1")
            if 4 <= ones <= 60:  # skip near-blank hashes (flat colours match everything)
                best, bestd = None, 99
                for h, rec in self._hashes:
                    d = hamming(p, h)
                    if d <= cfg.similar_threshold and d < bestd:
                        best, bestd = rec, d
                if best is not None:
                    old_px = (best.get("width") or 0) * (best.get("height") or 0)
                    if cfg.prefer_larger and pixels > old_px * 1.15:
                        return Decision("replace", best, False, bestd)
                    return Decision("duplicate", best, False, bestd)
        return Decision("new")
