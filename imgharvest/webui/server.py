"""Dependency-free web UI (http.server) - runs the same on Windows, Ubuntu and Termux."""
from __future__ import annotations

import hmac
import json
import mimetypes
import os
import platform
import re
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
import zipfile
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, unquote, urlsplit

from .. import __version__
from ..config import CrawlConfig
from ..crawler import Crawler
from ..utils import host_of, is_android, lan_ip, safe_name

STATIC_DIR = Path(__file__).parent
_caps_cache: dict = {}


# ------------------------------------------------------------------ capabilities
def capabilities(deep: bool = False) -> dict:
    if _caps_cache and not deep:
        return dict(_caps_cache)
    info = {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "android/termux": is_android(),
    }
    try:
        import PIL
        info["pillow"] = PIL.__version__
    except Exception:
        info["pillow"] = False
    try:
        import playwright  # noqa: F401
        info["playwright"] = True
    except Exception:
        info["playwright"] = False
    info["chromium_installed"] = None
    if info["playwright"] and deep or (info["playwright"] and not is_android()):
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as p:
                info["chromium_installed"] = os.path.exists(p.chromium.executable_path)
        except Exception:
            info["chromium_installed"] = False
    _caps_cache.update(info)
    return info


# ------------------------------------------------------------------------- jobs
class Job:
    def __init__(self, jid: str, cfg: CrawlConfig, folder: str):
        self.id, self.cfg, self.folder = jid, cfg, folder
        self.status = "queued"
        self.events: deque = deque(maxlen=300)
        self.stop = threading.Event()
        self.crawler: Optional[Crawler] = None
        self.summary: Optional[dict] = None
        self.error = ""
        self.created = time.time()
        self.finished: Optional[float] = None

    def emit(self, level: str, msg: str) -> None:
        if level == "debug":
            return
        self.events.append({"t": time.strftime("%H:%M:%S"), "level": level, "msg": msg})

    def run(self) -> None:
        self.status = "running"
        try:
            self.crawler = Crawler(self.cfg, emit=self.emit, stop=self.stop)
            self.summary = self.crawler.run()
            self.status = "stopped" if self.stop.is_set() else "done"
        except Exception as exc:
            self.status, self.error = "error", f"{type(exc).__name__}: {exc}"
            self.emit("error", self.error)
        finally:
            self.finished = time.time()

    def to_dict(self) -> dict:
        stats = self.crawler.stats.as_dict() if self.crawler else {}
        return {
            "id": self.id, "status": self.status, "folder": self.folder,
            "urls": self.cfg.urls or [self.cfg.url_template], "mode": self.cfg.mode,
            "stats": stats, "summary": self.summary, "error": self.error,
            "events": list(self.events)[-60:], "created": self.created,
            "elapsed": round((self.finished or time.time()) - self.created, 1),
        }


class App:
    def __init__(self, root: str, token: str = ""):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.token = token
        self.jobs: dict[str, Job] = {}
        self.lock = threading.Lock()

    def start_job(self, payload: dict) -> Job:
        payload = dict(payload)
        folder = str(payload.pop("folder", "") or "").strip()
        if "min_kb" in payload and payload["min_kb"] != "":
            payload["min_bytes"] = int(float(payload.pop("min_kb")) * 1024)
        payload.pop("min_kb", None)
        if "max_mb" in payload and payload["max_mb"] != "":
            payload["max_bytes"] = int(float(payload.pop("max_mb")) * 1024 * 1024)
        payload.pop("max_mb", None)
        payload.pop("out_dir", None)  # UI jobs always live under the configured root

        cfg = CrawlConfig.from_dict(payload)
        seeds = cfg.seed_urls()
        if not folder:
            folder = host_of(seeds[0]) if seeds else "images"
        folder = safe_name(folder, 60)
        cfg.out_dir = str(self.root / folder)
        cfg = cfg.normalized()   # raises ValueError for bad input

        with self.lock:
            for j in self.jobs.values():
                if j.folder == folder and j.status in ("queued", "running"):
                    raise ValueError(f"A job is already running in folder '{folder}'.")
            job = Job(uuid.uuid4().hex[:8], cfg, folder)
            self.jobs[job.id] = job
        threading.Thread(target=job.run, name=f"job-{job.id}", daemon=True).start()
        return job

    # ------------------------------------------------------------- library
    def folder_path(self, name: str) -> Optional[Path]:
        try:
            p = (self.root / name).resolve()
            p.relative_to(self.root)
        except (ValueError, OSError):
            return None
        return p if p.is_dir() else None

    def list_folders(self) -> list[dict]:
        out = []
        for d in sorted(self.root.iterdir()) if self.root.exists() else []:
            log = d / "download_log.json"
            if not d.is_dir() or not log.exists():
                continue
            recs = _read_log(d)
            kept = [r for r in recs if r.get("status") == "downloaded"]
            out.append({"name": d.name, "images": len(kept),
                        "bytes": sum(int(r.get("bytes") or 0) for r in kept),
                        "urls_logged": len(recs)})
        return out


def _read_log(folder: Path) -> list[dict]:
    try:
        data = json.loads((folder / "download_log.json").read_text(encoding="utf-8"))
        return data.get("records", []) if isinstance(data, dict) else data
    except (OSError, ValueError):
        return []


# --------------------------------------------------------------------- handler
class Handler(BaseHTTPRequestHandler):
    server_version = f"ImgHarvest/{__version__}"

    @property
    def app(self) -> App:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, *a) -> None:  # quiet
        pass

    # ---- helpers
    def _send(self, code: int, body: bytes, ctype: str, extra: Optional[dict] = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if getattr(self, "_set_cookie", None):
            self.send_header("Set-Cookie", f"ih_token={self._set_cookie}; Path=/; HttpOnly; SameSite=Strict")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _auth(self, query: dict) -> bool:
        tok = self.app.token
        if not tok:
            return True
        cookie = ""
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "ih_token":
                cookie = v
        given = self.headers.get("X-Token") or cookie or (query.get("token") or [""])[0]
        ok = hmac.compare_digest(given.encode(), tok.encode())
        if ok and not cookie and (query.get("token") or [""])[0]:
            self._set_cookie = tok
        return ok

    def _file(self, path: Path, download_name: str = "", ctype: str = "") -> None:
        ctype = ctype or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        extra = {"Content-Disposition": f'attachment; filename="{download_name}"'} if download_name else None
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "private, max-age=300")
        self.send_header("X-Content-Type-Options", "nosniff")
        if ctype == "image/svg+xml":  # never run scripts from downloaded SVGs
            self.send_header("Content-Security-Policy", "sandbox; default-src 'none'; style-src 'unsafe-inline'")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    # ---- GET
    def do_GET(self) -> None:
        u = urlsplit(self.path)
        path, q = unquote(u.path), parse_qs(u.query)
        if not self._auth(q):
            return self._json({"error": "unauthorized - open the URL with ?token=..."}, 401)
        try:
            if path == "/":
                return self._send(200, (STATIC_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
            if path == "/api/info":
                return self._json({"version": __version__, "root": str(self.app.root),
                                   "caps": capabilities(), "android": is_android()})
            if path == "/api/jobs":
                jobs = sorted(self.app.jobs.values(), key=lambda j: -j.created)
                return self._json([j.to_dict() for j in jobs])
            if path == "/api/folders":
                return self._json(self.app.list_folders())

            m = re.fullmatch(r"/api/folders/([^/]+)/images", path)
            if m:
                return self._images(m.group(1), q)
            m = re.fullmatch(r"/api/folders/([^/]+)/(zip|log\.csv|log\.json)", path)
            if m:
                return self._folder_download(m.group(1), m.group(2))
            m = re.fullmatch(r"/(files|thumb)/([^/]+)/(.+)", path)
            if m:
                return self._serve_file(m.group(1), m.group(2), m.group(3))
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            return self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)
        self._json({"error": "not found"}, 404)

    # ---- POST
    def do_POST(self) -> None:
        u = urlsplit(self.path)
        path, q = unquote(u.path), parse_qs(u.query)
        if not self._auth(q):
            return self._json({"error": "unauthorized"}, 401)
        # Require JSON content-type: forces a CORS preflight, which blocks cross-site form posts (CSRF).
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            return self._json({"error": "Content-Type must be application/json"}, 415)
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 1_000_000:
                return self._json({"error": "body too large"}, 413)
            payload = json.loads(self.rfile.read(n) or b"{}")
            if path == "/api/jobs":
                try:
                    job = self.app.start_job(payload)
                except ValueError as exc:
                    return self._json({"error": str(exc)}, 400)
                return self._json({"id": job.id, "folder": job.folder})
            m = re.fullmatch(r"/api/jobs/([\w-]+)/stop", path)
            if m:
                job = self.app.jobs.get(m.group(1))
                if not job:
                    return self._json({"error": "no such job"}, 404)
                job.stop.set()
                return self._json({"ok": True})
        except json.JSONDecodeError:
            return self._json({"error": "invalid JSON"}, 400)
        except Exception as exc:
            return self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)
        self._json({"error": "not found"}, 404)

    # ---- library endpoints
    def _images(self, folder: str, q: dict) -> None:
        d = self.app.folder_path(folder)
        if not d:
            return self._json({"error": "no such folder"}, 404)
        recs = [r for r in _read_log(d) if r.get("status") == "downloaded"
                and r.get("file") and (d / r["file"]).exists()]
        off = max(0, int((q.get("offset") or ["0"])[0]))
        lim = max(1, min(500, int((q.get("limit") or ["120"])[0])))
        items = [{"file": Path(r["file"]).name, "width": r.get("width"), "height": r.get("height"),
                  "bytes": r.get("bytes"), "url": r.get("url")} for r in recs[off:off + lim]]
        self._json({"total": len(recs), "offset": off, "items": items})

    def _folder_download(self, folder: str, what: str) -> None:
        d = self.app.folder_path(folder)
        if not d:
            return self._json({"error": "no such folder"}, 404)
        if what == "log.csv":
            p = d / "download_log.csv"
            return self._file(p, f"{folder}_log.csv", "text/csv") if p.exists() else self._json({"error": "no csv"}, 404)
        if what == "log.json":
            return self._file(d / "download_log.json", f"{folder}_log.json", "application/json")
        # zip: images are already compressed, so STORED is fast
        img_dir = d / "images"
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_STORED) as z:
                for f in sorted(img_dir.glob("*")):
                    if f.is_file() and not f.name.endswith(".part"):
                        z.write(f, f"{folder}/{f.name}")
            self._file(tmp_path, f"{folder}.zip", "application/zip")
        finally:
            tmp_path.unlink(missing_ok=True)

    def _serve_file(self, kind: str, folder: str, rest: str) -> None:
        d = self.app.folder_path(folder)
        if not d:
            return self._json({"error": "no such folder"}, 404)
        rel = rest if kind == "files" else f"images/{rest}"
        try:
            p = (d / rel).resolve()
            p.relative_to(d)
        except (ValueError, OSError):
            return self._json({"error": "bad path"}, 400)
        if not p.is_file():
            return self._json({"error": "not found"}, 404)
        if kind == "thumb":
            t = self._thumb(d, p)
            if t:
                return self._file(t, ctype="image/jpeg")
        self._file(p)

    @staticmethod
    def _thumb(folder: Path, src: Path, width: int = 360) -> Optional[Path]:
        cache = folder / ".thumbs"
        dst = cache / f"{src.stem}.jpg"
        try:
            if dst.exists() and dst.stat().st_mtime >= src.stat().st_mtime:
                return dst
            from PIL import Image
            cache.mkdir(exist_ok=True)
            with Image.open(src) as im:
                im.draft("RGB", (width * 2, width * 2))
                im = im.convert("RGB")
                im.thumbnail((width, width * 2))
                im.save(dst, "JPEG", quality=78)
            return dst
        except Exception:
            return None


def serve(host: str, port: int, root: str, token: str = "", open_browser: bool = False) -> int:
    app = App(root, token)
    try:
        httpd = ThreadingHTTPServer((host, port), Handler)
    except OSError as exc:
        print(f"error: cannot bind {host}:{port} - {exc}", file=sys.stderr)
        return 1
    httpd.daemon_threads = True
    httpd.app = app  # type: ignore[attr-defined]
    suffix = f"/?token={token}" if token else "/"
    local = f"http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{port}{suffix}"
    print(f"ImgHarvest UI  ->  {local}")
    if host in ("0.0.0.0", ""):
        print(f"On your LAN    ->  http://{lan_ip()}:{port}{suffix}")
        if not token:
            print("WARNING: no --token set; anyone on your network can start crawls on this machine.")
    print(f"Downloads in   ->  {app.root}\nPress Ctrl+C to stop.")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(local)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nBye.")
    finally:
        for j in app.jobs.values():
            j.stop.set()
        httpd.server_close()
    return 0
