"""Small cross-platform helpers (Windows / Ubuntu / Android-Termux)."""
from __future__ import annotations

import os
import re
import socket
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urldefrag, urlsplit

_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f\s]+')
_RESERVED = (
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def is_android() -> bool:
    """True inside Termux / other Android Python environments."""
    return "ANDROID_ROOT" in os.environ or "com.termux" in os.environ.get("PREFIX", "")


def default_output_root() -> Path:
    """Where downloads go by default.

    Android/Termux: shared 'Download' folder if `termux-setup-storage` was run,
    otherwise ~/ImgHarvest.  Windows/Linux: ~/ImgHarvest.
    """
    home = Path.home()
    if is_android():
        for p in (
            home / "storage" / "downloads",
            home / "storage" / "shared" / "Download",
            Path("/sdcard/Download"),
        ):
            if p.is_dir():
                return p / "ImgHarvest"
    return home / "ImgHarvest"


def ensure_scheme(url: str) -> str:
    url = url.strip()
    if url and not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
        url = "https://" + url
    return url


def canon_url(url: str) -> str:
    """Strip fragment + surrounding whitespace."""
    return urldefrag(url.strip())[0]


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def safe_name(text: str, maxlen: int = 50) -> str:
    """Filesystem-safe name that keeps Unicode (Devanagari etc.) readable.

    Windows-safe (no reserved chars / names / trailing dots) and short enough
    for Android's 255-byte filename limit even with 3-byte UTF-8 characters.
    """
    text = unquote(text or "")
    text = _BAD_CHARS.sub("_", text).strip("._ ")
    text = text[:maxlen].rstrip("._ ")
    if not text:
        return "image"
    if text.lower() in _RESERVED:
        text = "_" + text
    return text


def stem_from_url(url: str) -> str:
    path = unquote(urlsplit(url).path)
    stem = Path(path).stem if path and path != "/" else ""
    return safe_name(stem or host_of(url) or "image")


def human_bytes(n: float) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
