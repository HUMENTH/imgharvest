# ImgHarvest

Modular image crawler + bulk downloader with a web UI.
Runs on **Ubuntu 26.04**, **Windows 11** and **Android 16+ (Termux)**.

| You asked for | Where it lives |
|---|---|
| Crawl image links & bulk download | `crawler.py`, `pipeline.py` |
| Multi-page crawl (depth, page templates, `rel=next`) | `crawler.py`, `extractor.py` |
| JavaScript-rendered pages | `browser.py` (Playwright) |
| Click "Load more" / "Next page", paginated galleries, infinite scroll | `browser.py` |
| Filter small images / icons / tracking pixels | `filters.py` |
| CSS background images (inline, `<style>`, external CSS, computed styles) | `extractor.py`, `browser.py` |
| Skip exact + perceptual duplicates | `dedupe.py` (SHA-256 + dHash) |
| CSV / JSON log of everything | `log.py` → `download_log.json` / `.csv` |
| Retry with exponential backoff, skip URLs already logged | `net.py`, `pipeline.py`, `log.py` |
| Web UI | `webui/` (stdlib only, no Flask) |

## Install

Python **3.10+** is needed (Playwright's requirement). Core deps: `requests`, `beautifulsoup4`, `Pillow` — all pure-Python/wheel installs.

**Ubuntu 26.04**
```bash
./install_ubuntu.sh --browser     # omit --browser for static-only
./start_ui.sh
```
Ubuntu 26.04 blocks system-wide `pip`, so the script uses a virtualenv. It needs Playwright **≥ 1.61** (earlier versions don't recognise 26.04) — already pinned in `requirements-browser.txt`.

**Windows 11**
```bat
winget install Python.Python.3.12     :: if Python isn't installed
install_windows.bat --browser
start_ui.bat
```

**Android 16 (Termux)** — install Termux from F-Droid or GitHub, *not* the Play Store.

Do **not** run the project from the Download folder / `/storage/emulated/0`: Android shared storage has no symlinks and no executable bit, so a Python venv and `./script.sh` fail there (`Permission denied`, `lib64` error). The installer handles this by copying itself to Termux's private home:
```bash
bash install_termux.sh            # run with "bash"; copies to ~/imgharvest, builds the venv there
cd ~/imgharvest && bash start_ui.sh      # open http://127.0.0.1:8765 in Chrome
```
Images are saved to `Download/ImgHarvest` (after `termux-setup-storage`, which the installer triggers), or `~/ImgHarvest` if you decline the permission.
Playwright has no Android/Termux build, so **browser mode needs Ubuntu inside Termux**:
```bash
bash install_android_proot.sh     # one-time, ~2-3 GB
bash ~/start_ui_proot.sh          # downloads go to /sdcard/Download/ImgHarvest
```
Android tips for long crawls:
- `termux-wake-lock` keeps Termux awake. On HyperOS/MIUI also set Termux's battery mode to "No restrictions" and lock it in the recent-apps screen, otherwise the system may kill it when the screen is off.
- Android 12+ may kill background Termux processes ("signal 9"). With your Magisk root you can lift that limit — the commonly used switches are `settings put global settings_enable_monitor_phantom_procs false` and `device_config put activity_manager max_phantom_processes 2147483647` (run as root; behaviour on Android 16 isn't something I could verify).
- Run `termux-setup-storage` once so downloads can go to the shared Download folder.

Check any setup with: `python -m imgharvest doctor`

## Web UI

```bash
python -m imgharvest ui                       # http://127.0.0.1:8765
python -m imgharvest ui --host 0.0.0.0 --token mysecret    # reachable from your LAN
```
Tabs: **New crawl** (form), **Jobs** (live counters + log + Stop), **Library** (thumbnail gallery, ZIP / CSV / JSON download).
Using the **same folder name** for another crawl resumes it — URLs already in that folder's log are skipped.
Pass `--token` whenever you use `--host 0.0.0.0`: the UI can start crawls and write files on the machine.

## Command line

```bash
# simple: static crawl, auto-fallback to browser if the page has < 3 images
python -m imgharvest crawl https://example.com/gallery -o ./pics

# many pages: follow links 2 levels deep, stay on the domain, max 100 pages
python -m imgharvest crawl https://example.com --depth 2 --max-pages 100

# numbered pages
python -m imgharvest crawl --url-template "https://example.com/gallery?page={n}" --pages 1-30

# JavaScript site with a "Load more" button / "Next" links
python -m imgharvest crawl https://example.com/photos --mode browser \
       --load-more "button.load-more" --next-selector "a.next" --max-clicks 50

# filters: skip < 300x300 px, < 20 KB, banners wider than 6:1
python -m imgharvest crawl URL --min-width 300 --min-height 300 --min-kb 20 --max-aspect 6

# dedupe tuning / off
python -m imgharvest crawl URL --similar-threshold 8
python -m imgharvest crawl URL --no-dedupe-similar --no-dedupe-exact

# flaky server: 8 retries, 2 s backoff base (2, 4, 8, ... capped at --backoff-max)
python -m imgharvest crawl URL --retries 8 --backoff 2 --backoff-max 60

# login / hotlink protected: pass cookies + headers
python -m imgharvest crawl URL --cookies "session=abc" --header "Referer: https://example.com/"

# everything from a JSON file (CLI flags override it)
python -m imgharvest crawl --config my_job.json
```
`python -m imgharvest crawl --help` lists every flag. Config files use the field names of `CrawlConfig` (`imgharvest/config.py`), e.g. `{"urls": ["https://..."], "min_width": 300, "mode": "static"}`.

Python API:
```python
from imgharvest.config import CrawlConfig
from imgharvest.crawler import Crawler
summary = Crawler(CrawlConfig(urls=["https://example.com"], out_dir="pics")).run()
```

## How it works

```
seed URLs ──► Crawler (BFS, robots.txt, delay) ──► StaticFetcher  (requests)
                    │                          └─► BrowserFetcher (Playwright: scroll, load-more, next)
                    ▼
              extractor.py  ── <img>/srcset/lazy attrs/<picture>/og:image/<a href=img>/CSS bg ──► Candidate URLs
                    ▼
           thread pool ► Pipeline.handle(url)
                         1. already in log?          → skip
                         2. URL blocklist (favicon, sprite, pixel, trackers, .ico, .svg)
                         3. GET with retry + exponential backoff (+jitter, honours Retry-After)
                         4. real size check (min width/height/bytes/aspect)
                         5. SHA-256 exact dup, dHash near-dup (keeps the larger one)
                         6. save images/<name>_<sha8>.<ext>  → log record
```

**Output folder**
```
<out>/images/…                 the pictures (readable Unicode names, e.g. चित्र_एक_2ee029e6.jpg)
<out>/download_log.json        one record per URL: status, reason, file, size, sha256, phash, source, page, attempts, time
<out>/download_log.csv         same, for Excel (UTF-8 with BOM so Hindi displays correctly)
```
Statuses: `downloaded`, `duplicate`, `replaced` (a smaller near-duplicate later superseded by a larger one), `filtered`, `failed`.

**Resume rules** (next run on the same folder): `downloaded` (file still on disk), `duplicate`, `replaced` → skipped. `failed` → retried (`--no-retry-failed` to skip). `filtered` → skipped, unless you changed filters and pass `--retry-filtered`.

**Retries**: connection errors, timeouts, broken streams, HTTP 408/425/429/500/502/503/504/522/524 are retried with delay = `backoff_base × 2^attempt` (capped, ×0.5–1.0 jitter). 404/403/other 4xx and TLS certificate errors are not retried.

**Browser mode** per page: render → scroll in viewport steps (fires lazy-loaders) → click "Load more" until it disappears or stops adding content → snapshot → click "Next" → repeat. Besides the DOM it also collects computed CSS backgrounds, `<img>.currentSrc` + natural size, and image requests seen on the network. Browser cookies are copied to the download session so logged-in/consent-gated images work. When running as root (Docker, proot) Chromium gets `--no-sandbox` automatically. `--browser-path` lets you use an existing Chromium/Chrome.

## Limits & notes

- **Near-duplicate detection** uses a 64-bit dHash with a linear scan: fine for tens of thousands of images; beyond that it will slow down. Flat/near-blank images only get exact-duplicate checks.
- AVIF/HEIC/JXL that your Pillow can't decode are saved as-is ("unverified-format"), with exact-dedupe and byte-size filtering only. Animated GIF/WebP are hashed on the first frame. SVG is off by default (`--svg`).
- `data:` URIs are ignored.
- "Min width/height" drops an image if *either* side is below the limit.
- robots.txt is obeyed by default (`--no-robots` to disable). Respect each site's terms and copyright; use `--delay` and fewer `--workers` on small sites.
- Auto "Next" detection is heuristic (rel=next, `.next`, aria-label, link text "Next/Older/अगला/आगे/›"). If it picks wrong, give `--next-selector` / `--load-more`.

## Tests

```bash
python -m unittest -v          # static + UI tests always; browser tests need Playwright + Chromium
```
`tests/test_static.py` builds a local site (lazy images, srcset, CSS, duplicates, tracking pixel, a server that 503s twice, `rel=next`) and checks results + resume. `tests/test_browser.py` drives real Chromium against a JS-only site (JS-injected images, 2 load-more batches, scroll-triggered lazy image, JS-set CSS background, Next page).

## Layout
```
imgharvest/  config.py  models.py  utils.py  net.py  robots.py
             extractor.py  filters.py  dedupe.py  log.py  pipeline.py
             browser.py  crawler.py  cli.py  webui/{server.py,index.html}
tests/   install_*.sh|bat   start_ui.sh|bat   requirements*.txt
```
