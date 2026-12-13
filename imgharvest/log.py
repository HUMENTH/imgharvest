"""download_log.json / download_log.csv - the resume database.

One record per URL (latest outcome wins).  On the next run, URLs already in the
log are skipped according to their status (see Pipeline._should_skip).
"""
from __future__ import annotations

import csv
import json
import os
import threading
import time
from pathlib import Path
from typing import Optional

from .config import CrawlConfig
from .utils import now_iso

FIELDS = [
    "url", "status", "reason", "file", "width", "height", "bytes", "content_type",
    "sha256", "phash", "duplicate_of", "replaced_by", "source", "page_url",
    "attempts", "timestamp",
]


class DownloadLog:
    def __init__(self, root: Path, cfg: CrawlConfig):
        self.root = root
        self.json_path = root / cfg.log_json if cfg.log_json else None
        self.csv_path = root / cfg.log_csv if cfg.log_csv else None
        self.flush_every = cfg.flush_every
        self._lock = threading.RLock()
        self._by_url: dict[str, dict] = {}
        self._dirty = 0
        self._csv_warned = False
        self._load()

    # ---------------------------------------------------------------- load
    def _load(self) -> None:
        p = self.json_path
        if not p or not p.exists():
            return
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            recs = data.get("records", []) if isinstance(data, dict) else data
        except (ValueError, OSError):
            try:  # corrupt log: keep it for inspection, start fresh
                p.rename(p.with_name(f"{p.name}.corrupt-{int(time.time())}"))
            except OSError:
                pass
            return
        for r in recs:
            if isinstance(r, dict) and r.get("url"):
                self._by_url[r["url"]] = r

    # ----------------------------------------------------------------- api
    def records(self) -> list[dict]:
        with self._lock:
            return list(self._by_url.values())

    def get(self, url: str) -> Optional[dict]:
        with self._lock:
            return self._by_url.get(url)

    def add(self, rec: dict) -> None:
        rec.setdefault("timestamp", now_iso())
        with self._lock:
            self._by_url[rec["url"]] = rec
            self._dirty += 1
            if self._dirty >= max(self.flush_every, len(self._by_url) // 10):
                self._flush_locked()

    def touch(self) -> None:
        with self._lock:
            self._dirty += 1

    def flush(self) -> None:
        with self._lock:
            self._flush_locked()

    # --------------------------------------------------------------- write
    def _flush_locked(self) -> None:
        if not self._dirty and self.json_path and self.json_path.exists():
            return
        recs = list(self._by_url.values())
        if self.json_path:
            payload = {"version": 1, "updated": now_iso(), "records": recs}
            self._atomic_write(self.json_path,
                               json.dumps(payload, ensure_ascii=False, indent=2))
        if self.csv_path:
            try:
                tmp = self.csv_path.with_name(self.csv_path.name + ".tmp")
                with open(tmp, "w", newline="", encoding="utf-8-sig") as fh:  # BOM: Excel-friendly
                    w = csv.DictWriter(fh, fieldnames=FIELDS, extrasaction="ignore")
                    w.writeheader()
                    for r in recs:
                        w.writerow({k: r.get(k, "") for k in FIELDS})
                os.replace(tmp, self.csv_path)
            except OSError:
                # e.g. CSV open in Excel on Windows - JSON is still saved; retry next flush
                self._csv_warned = True
        self._dirty = 0

    @staticmethod
    def _atomic_write(path: Path, text: str) -> None:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
