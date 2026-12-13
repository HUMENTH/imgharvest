"""HTTP layer: one shared session + GET with retry / exponential backoff."""
from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Callable, Optional

import requests
from requests.adapters import HTTPAdapter

from .config import DEFAULT_UA, CrawlConfig

# Transient HTTP statuses worth retrying. 404/403/410 etc. are NOT retried.
RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504, 522, 524}


class SkipDownload(Exception):
    """Raised by a precheck to abandon a download on purpose (not an error)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class FetchError(Exception):
    def __init__(self, message: str, status: Optional[int] = None,
                 retryable: bool = False, attempts: int = 1):
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        self.attempts = attempts


class _Transient(Exception):
    pass


@dataclass
class FetchResult:
    content: bytes
    content_type: str
    status: int
    url: str
    attempts: int
    headers: dict = field(default_factory=dict)


def make_session(cfg: CrawlConfig) -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": cfg.user_agent or DEFAULT_UA,
        "Accept-Language": "en-US,en;q=0.9,hi;q=0.8",
    })
    pool = cfg.workers + 4
    adapter = HTTPAdapter(pool_connections=pool, pool_maxsize=pool, max_retries=0)
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    for line in cfg.headers:
        if ":" in line:
            k, v = line.split(":", 1)
            s.headers[k.strip()] = v.strip()
    for part in (cfg.cookies or "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            s.cookies.set(k.strip(), v.strip())
    if cfg.proxy:
        s.proxies.update({"http": cfg.proxy, "https": cfg.proxy})
    return s


def backoff_delay(attempt: int, base: float, cap: float,
                  retry_after: Optional[float] = None) -> float:
    """Exponential backoff with jitter: base * 2^attempt, capped, x[0.5..1.0]."""
    delay = min(cap, base * (2 ** attempt)) * random.uniform(0.5, 1.0)
    if retry_after:
        delay = max(delay, min(retry_after, cap))
    return delay


def _retry_after(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        dt = parsedate_to_datetime(value)
        return max(0.0, dt.timestamp() - time.time())
    except (TypeError, ValueError):
        return None


def get_with_retry(
    session: requests.Session,
    url: str,
    cfg: CrawlConfig,
    *,
    referer: str = "",
    accept: str = "*/*",
    max_bytes: int = 0,
    precheck: Optional[Callable[[requests.Response, str], None]] = None,
    stop: Optional[threading.Event] = None,
    on_retry: Optional[Callable[[int, int, float, str], None]] = None,
    retries: Optional[int] = None,
) -> FetchResult:
    """GET `url`, retrying transient failures with exponential backoff.

    Retried: connection errors, timeouts, broken streams, HTTP 408/425/429/5xx
    (honouring Retry-After). Not retried: 4xx, bad URLs, TLS cert errors.
    """
    retries = cfg.retries if retries is None else retries
    headers = {"Accept": accept}
    if referer:
        headers["Referer"] = referer

    last_err, last_status, attempts = "unknown error", None, 0
    for attempt in range(retries + 1):
        attempts = attempt + 1
        if stop is not None and stop.is_set():
            raise FetchError("stopped", attempts=attempts)
        retry_after = None
        try:
            with session.get(url, headers=headers, timeout=cfg.timeout, stream=True,
                             verify=cfg.verify_ssl, allow_redirects=True) as r:
                status = r.status_code
                if status in RETRY_STATUS:
                    last_err, last_status = f"HTTP {status}", status
                    retry_after = _retry_after(r.headers.get("Retry-After"))
                    raise _Transient()
                if status >= 400:
                    raise FetchError(f"HTTP {status}", status=status, attempts=attempts)

                ctype = r.headers.get("Content-Type", "").split(";")[0].strip().lower()
                if precheck is not None:
                    precheck(r, ctype)
                clen = r.headers.get("Content-Length", "")
                if max_bytes and clen.isdigit() and int(clen) > max_bytes:
                    raise SkipDownload("too-large")

                buf = bytearray()
                for chunk in r.iter_content(65536):
                    if not chunk:
                        continue
                    buf.extend(chunk)
                    if max_bytes and len(buf) > max_bytes:
                        raise SkipDownload("too-large")
                    if stop is not None and stop.is_set():
                        raise FetchError("stopped", attempts=attempts)
                return FetchResult(bytes(buf), ctype, status, r.url, attempts, dict(r.headers))
        except _Transient:
            pass
        except requests.exceptions.SSLError as exc:
            raise FetchError(f"SSL error: {str(exc)[:100]}", attempts=attempts)
        except (requests.ConnectionError, requests.Timeout,
                requests.exceptions.ChunkedEncodingError) as exc:
            last_err = f"{type(exc).__name__}: {str(exc)[:100]}"
        except requests.RequestException as exc:  # invalid URL, too many redirects...
            raise FetchError(f"{type(exc).__name__}: {str(exc)[:100]}", attempts=attempts)

        if attempt < retries:
            delay = backoff_delay(attempt, cfg.backoff_base, cfg.backoff_max, retry_after)
            if on_retry:
                on_retry(attempt + 1, retries, delay, last_err)
            if stop is not None:
                if stop.wait(delay):
                    raise FetchError("stopped", attempts=attempts)
            else:
                time.sleep(delay)

    raise FetchError(f"{last_err} (gave up after {attempts} attempts)",
                     status=last_status, retryable=True, attempts=attempts)


def decode_html(content: bytes, content_type_header: str = "") -> str:
    """Decode bytes -> str using header charset, <meta charset>, else UTF-8."""
    import re

    enc = None
    m = re.search(r"charset=([\w\-]+)", content_type_header or "", re.I)
    if m:
        enc = m.group(1)
    if not enc:
        m = re.search(rb"""<meta[^>]+charset=["']?\s*([\w\-]+)""", content[:4096], re.I)
        if m:
            enc = m.group(1).decode("ascii", "ignore")
    for candidate in (enc, "utf-8"):
        if candidate:
            try:
                return content.decode(candidate, errors="replace")
            except LookupError:
                continue
    return content.decode("utf-8", errors="replace")
