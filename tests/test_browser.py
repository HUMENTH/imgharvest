"""Browser-mode tests (skipped automatically if Playwright/Chromium isn't available)."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import unittest
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from imgharvest.browser import playwright_available
from imgharvest.config import CrawlConfig
from imgharvest.crawler import Crawler
from tests.test_static import make_art


def chromium_ok() -> bool:
    if not playwright_available():
        return False
    if os.environ.get("IMGHARVEST_CHROMIUM"):
        return True
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            return os.path.exists(p.chromium.executable_path)
    except Exception:
        return False


class Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


JS_PAGE = """<html><head><title>js</title></head><body>
<div id="g"></div>
<button id="more" class="load-more">Load more</button>
<div id="hero" style="width:300px;height:200px"></div>
<div style="height:3500px">spacer</div>
<img id="lazy" data-lazyscroll="lazyscroll" width="300" height="200">
<a class="next" href="js2.html">Next</a>
<script>
let batch = 0;
function addBatch(){
  for (let i = 0; i < 3; i++) {
    const im = document.createElement('img'); im.src = 'img/dyn' + (batch*3+i) + '.jpg'; im.width = 200;
    document.getElementById('g').appendChild(im);
  }
  batch++; if (batch >= 3) document.getElementById('more').remove();
}
setTimeout(addBatch, 300);                       // first batch exists only after JS runs
document.getElementById('more').onclick = addBatch;
document.getElementById('hero').style.backgroundImage = "url('img/herobg.jpg')";
const io = new IntersectionObserver(es => es.forEach(e => { if (e.isIntersecting) e.target.src = 'img/' + e.target.dataset.lazyscroll + '.jpg'; }));
io.observe(document.getElementById('lazy'));     // only loads when scrolled into view
</script></body></html>"""


@unittest.skipUnless(chromium_ok(), "Playwright/Chromium not available")
class BrowserCrawlTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        site = cls.tmp / "site"
        (site / "img").mkdir(parents=True)
        names = [f"dyn{i}" for i in range(9)] + ["herobg", "lazyscroll", "p2"]
        for i, n in enumerate(names):
            make_art(100 + i * 7, (360 + i * 10, 280)).save(site / f"img/{n}.jpg", quality=90)
        (site / "js.html").write_text(JS_PAGE, encoding="utf-8")
        (site / "js2.html").write_text(
            '<html><body><img src="img/p2.jpg"><script>1</script></body></html>', encoding="utf-8")
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), partial(Quiet, directory=str(site)))
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _run(self, name: str, **kw) -> tuple[dict, dict]:
        out = self.tmp / name
        cfg = dict(urls=[self.base + "/js.html"], out_dir=str(out), delay=0, respect_robots=False,
                   backoff_base=0.02, scroll_pause_ms=120, click_pause_ms=250, settle_timeout_ms=2500,
                   max_pages=3, dedupe_similar=False)
        if os.environ.get("IMGHARVEST_CHROMIUM"):
            cfg["browser_path"] = os.environ["IMGHARVEST_CHROMIUM"]
        cfg.update(kw)
        summary = Crawler(CrawlConfig.from_dict(cfg)).run()
        recs = json.loads((out / "download_log.json").read_text(encoding="utf-8"))["records"]
        return summary, {r["url"].rsplit("/", 1)[-1]: r for r in recs}

    def test_browser_scroll_loadmore_next(self):
        s, recs = self._run("b1", mode="browser")
        got = sorted(k for k, v in recs.items() if v["status"] == "downloaded")
        print("\nbrowser downloaded:", got)
        want = sorted([f"dyn{i}.jpg" for i in range(9)] + ["herobg.jpg", "lazyscroll.jpg", "p2.jpg"])
        self.assertEqual(got, want)    # JS images + 2 load-more batches + CSS bg + scroll-lazy + next page
        self.assertEqual(recs["herobg.jpg"]["source"] in ("css-computed", "network", "dom-img"), True)

    def test_auto_falls_back_to_browser(self):
        s, recs = self._run("b2", mode="auto", follow_pagination=False)
        got = {k for k, v in recs.items() if v["status"] == "downloaded"}
        self.assertTrue({"dyn0.jpg", "dyn8.jpg", "herobg.jpg"} <= got, got)

    def test_static_alone_misses_js_images(self):
        s, recs = self._run("b3", mode="static", follow_pagination=False)
        got = {k for k, v in recs.items() if v["status"] == "downloaded"}
        self.assertNotIn("dyn0.jpg", got)


if __name__ == "__main__":
    unittest.main()
