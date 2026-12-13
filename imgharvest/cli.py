"""CLI:  python -m imgharvest {crawl|ui|doctor} ..."""
from __future__ import annotations

import argparse
import json
import platform
import signal
import sys
import threading
from pathlib import Path

from . import __version__
from .config import CrawlConfig
from .utils import default_output_root, is_android

B = argparse.BooleanOptionalAction

# (flag, config field, argparse kwargs). All defaults None => "not given, keep config default".
OPTIONS = [
    ("--url-template", "url_template", dict(help="URL with {n}, e.g. 'https://site/gallery?page={n}'")),
    ("--mode", "mode", dict(choices=["auto", "static", "browser"],
                            help="auto = static first, browser if few images found [default]")),
    ("--depth", "max_depth", dict(type=int, help="follow links N levels deep (default 0)")),
    ("--max-pages", "max_pages", dict(type=int, help="stop after N pages (default 25)")),
    ("--same-domain", "same_domain", dict(action=B, help="stay on the start domain (default on)")),
    ("--subdomains", "include_subdomains", dict(action=B)),
    ("--follow-pattern", "follow_pattern", dict(help="regex: only follow matching links")),
    ("--exclude-pattern", "exclude_pattern", dict(help="regex: never follow matching links")),
    ("--pagination", "follow_pagination", dict(action=B, help="follow rel=next / Next buttons")),
    ("--robots", "respect_robots", dict(action=B, help="obey robots.txt (default on)")),
    ("--delay", "delay", dict(type=float, help="seconds between pages (default 0.5)")),
    ("--css", "css_backgrounds", dict(action=B, help="extract CSS background images")),
    ("--meta", "meta_images", dict(action=B, help="og:image / twitter:image")),
    ("--image-links", "follow_image_links", dict(action=B, help="<a href=full.jpg> links")),
    ("--svg", "include_svg", dict(action=B, help="also keep SVG files")),
    ("--min-width", "min_width", dict(type=int)),
    ("--min-height", "min_height", dict(type=int)),
    ("--max-aspect", "max_aspect_ratio", dict(type=float, help="drop banners/lines wider than N:1")),
    ("--builtin-blocklist", "builtin_blocklist", dict(action=B, help="favicon/sprite/tracker URL patterns")),
    ("--dedupe-exact", "dedupe_exact", dict(action=B)),
    ("--dedupe-similar", "dedupe_similar", dict(action=B)),
    ("--similar-threshold", "similar_threshold", dict(type=int, help="max dHash Hamming distance (default 5)")),
    ("--prefer-larger", "prefer_larger", dict(action=B, help="keep higher-res of near-duplicates")),
    ("--workers", "workers", dict(type=int)),
    ("--timeout", "timeout", dict(type=float)),
    ("--retries", "retries", dict(type=int, help="retry transient errors N times (default 4)")),
    ("--backoff", "backoff_base", dict(type=float, help="backoff base seconds (default 1.0)")),
    ("--backoff-max", "backoff_max", dict(type=float)),
    ("--user-agent", "user_agent", dict()),
    ("--cookies", "cookies", dict(help="'a=b; c=d'")),
    ("--proxy", "proxy", dict()),
    ("--verify-ssl", "verify_ssl", dict(action=B)),
    ("--retry-failed", "retry_failed", dict(action=B, help="retry failed URLs on re-run (default on)")),
    ("--retry-filtered", "retry_filtered", dict(action=B, help="re-check filtered URLs on re-run")),
    ("--headless", "headless", dict(action=B)),
    ("--browser-path", "browser_path", dict(help="path to an existing Chromium/Chrome binary")),
    ("--no-sandbox", "browser_no_sandbox", dict(action="store_true", help="Chromium --no-sandbox")),
    ("--load-more", "load_more_selector", dict(metavar="CSS", help="CSS selector of 'Load more' button")),
    ("--max-clicks", "max_clicks", dict(type=int)),
    ("--next-selector", "next_selector", dict(metavar="CSS", help="CSS selector of 'Next page' link/button")),
    ("--max-next", "max_next", dict(type=int)),
    ("--scroll", "auto_scroll", dict(action=B, help="auto-scroll to trigger lazy loading")),
]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="imgharvest",
                                description="Crawl websites and bulk-download images.")
    p.add_argument("--version", action="version", version=f"imgharvest {__version__}")
    sub = p.add_subparsers(dest="cmd")

    c = sub.add_parser("crawl", help="crawl URL(s) and download images")
    c.add_argument("urls", nargs="*", help="start URL(s)")
    c.add_argument("-o", "--out", dest="out_dir", help="output folder")
    c.add_argument("--config", help="JSON config file (CLI flags override it)")
    c.add_argument("--pages", help="with --url-template: range like 1-10")
    c.add_argument("--min-kb", type=float, help="drop files smaller than N KB (default 2)")
    c.add_argument("--max-mb", type=float, help="skip files larger than N MB (default 50)")
    c.add_argument("--block", action="append", dest="block_patterns", metavar="REGEX",
                   help="extra URL regex to skip (repeatable)")
    c.add_argument("--header", action="append", dest="headers", metavar="'Name: value'")
    c.add_argument("-v", "--verbose", action="store_true", help="show skipped/filtered URLs")
    for flag, dest, kw in OPTIONS:
        c.add_argument(flag, dest=dest, default=None, **kw)

    u = sub.add_parser("ui", help="start the web UI")
    u.add_argument("--host", default="127.0.0.1", help="use 0.0.0.0 to open it to your LAN")
    u.add_argument("--port", type=int, default=8765)
    u.add_argument("--root", default=str(default_output_root()), help="downloads root folder")
    u.add_argument("--token", default="", help="require this token (recommended with --host 0.0.0.0)")
    u.add_argument("--open", action="store_true", help="open the browser")

    sub.add_parser("doctor", help="check dependencies / browser availability")
    return p


def _args_to_config(args) -> CrawlConfig:
    data: dict = {}
    if args.config:
        data.update(json.loads(Path(args.config).read_text(encoding="utf-8")))
    if args.urls:
        data["urls"] = list(args.urls)
    for _flag, dest, _kw in OPTIONS:
        v = getattr(args, dest, None)
        if v is not None:
            data[dest] = v
    for dest in ("out_dir", "block_patterns", "headers"):
        v = getattr(args, dest, None)
        if v:
            data[dest] = v
    if args.min_kb is not None:
        data["min_bytes"] = int(args.min_kb * 1024)
    if args.max_mb is not None:
        data["max_bytes"] = int(args.max_mb * 1024 * 1024)
    if args.pages:
        a, _, b = args.pages.partition("-")
        data["template_start"], data["template_end"] = int(a), int(b or a)
    return CrawlConfig.from_dict(data)


def cmd_crawl(args) -> int:
    from .crawler import Crawler

    try:
        cfg = _args_to_config(args)
        crawler = Crawler(cfg, emit=_make_emit(args.verbose))
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    stop = crawler.stop
    signal.signal(signal.SIGINT, lambda *_: (print("\nStopping... (Ctrl+C again to force quit)"),
                                             stop.set(), signal.signal(signal.SIGINT, signal.SIG_DFL)))
    crawler.run()
    return 130 if stop.is_set() else 0


def _make_emit(verbose: bool):
    lock = threading.Lock()

    def emit(level: str, msg: str) -> None:
        if level == "debug" and not verbose:
            return
        with lock:
            print(msg, file=sys.stderr if level == "error" else sys.stdout, flush=True)
    return emit


def cmd_ui(args) -> int:
    from .webui.server import serve

    return serve(args.host, args.port, args.root, args.token, args.open)


def cmd_doctor(_args) -> int:
    from .webui.server import capabilities

    caps = capabilities(deep=True)
    print(f"imgharvest {__version__}")
    for k, v in caps.items():
        print(f"  {k:18} {v}")
    if is_android() and not caps.get("playwright"):
        print("\nAndroid note: browser mode needs Ubuntu inside proot (see README). "
              "Static mode works natively in Termux.")
    elif not caps.get("playwright"):
        print("\nBrowser mode unavailable: pip install -r requirements-browser.txt "
              "&& python -m playwright install chromium")
    elif not caps.get("chromium_installed"):
        print("\nPlaywright is installed but Chromium is missing: "
              "python -m playwright install chromium")
    return 0


def main(argv=None) -> None:
    for stream in (sys.stdout, sys.stderr):   # Windows consoles: never crash on Hindi/Unicode
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd is None:
        parser.print_help()
        sys.exit(0)
    sys.exit({"crawl": cmd_crawl, "ui": cmd_ui, "doctor": cmd_doctor}[args.cmd](args))
