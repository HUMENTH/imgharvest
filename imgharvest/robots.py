from __future__ import annotations

import threading
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import requests

from .config import CrawlConfig


class RobotsCache:
    """Lenient robots.txt check: any fetch problem => allowed."""

    def __init__(self, session: requests.Session, cfg: CrawlConfig):
        self.session = session
        self.enabled = cfg.respect_robots
        self.verify = cfg.verify_ssl
        self._cache: dict[str, RobotFileParser | None] = {}
        self._lock = threading.Lock()

    def allowed(self, url: str) -> bool:
        if not self.enabled:
            return True
        sp = urlsplit(url)
        origin = f"{sp.scheme}://{sp.netloc}"
        with self._lock:
            if origin not in self._cache:
                self._cache[origin] = self._fetch(origin)
            rp = self._cache[origin]
        return True if rp is None else rp.can_fetch("*", url)

    def _fetch(self, origin: str):
        try:
            r = self.session.get(origin + "/robots.txt", timeout=10, verify=self.verify)
            if r.status_code != 200:
                return None
            rp = RobotFileParser()
            rp.parse(r.text.splitlines())
            return rp
        except requests.RequestException:
            return None
