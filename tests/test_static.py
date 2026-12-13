"""End-to-end test of static mode against a local website.  Run:  python -m unittest -v"""
from __future__ import annotations

import json
import random
import shutil
import tempfile
import threading
import unittest
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PIL import Image, ImageDraw

from imgharvest.config import CrawlConfig
from imgharvest.crawler import Crawler
from imgharvest.extractor import extract_page, parse_srcset


def make_art(seed: int, size=(640, 480)) -> Image.Image:
    """Distinct synthetic picture (random shapes) so perceptual hashes differ."""
    rnd = random.Random(seed)
    im = Image.new("RGB", size, (rnd.randrange(256),) * 3)
    d = ImageDraw.Draw(im)
    for _ in range(14):
        x0, y0 = rnd.randrange(size[0]), rnd.randrange(size[1])
        x1, y1 = x0 + rnd.randrange(30, 300), y0 + rnd.randrange(30, 300)
        col = tuple(rnd.randrange(256) for _ in range(3))
        (d.ellipse if rnd.random() < .5 else d.rectangle)([x0, y0, x1, y1], fill=col)
    return im


class SiteHandler(SimpleHTTPRequestHandler):
    flaky_hits = 0

    def do_GET(self):
        if self.path.startswith("/flaky.jpg"):
            type(self).flaky_hits += 1
            if type(self).flaky_hits <= 2:          # fail twice with 503, then succeed
                self.send_response(503)
                self.send_header("Retry-After", "0")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.path = "/img/flaky.jpg"
        return super().do_GET()

    def log_message(self, *a):
        pass


class StaticCrawlTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        site = cls.tmp / "site"
        (site / "img").mkdir(parents=True)
        A = make_art(1)
        A.save(site / "img/a_full.jpg", quality=92)
        A.resize((320, 240)).save(site / "img/a_thumb.jpg", quality=90)       # near-duplicate, smaller
        make_art(2).save(site / "img/b.png")
        shutil.copy(site / "img/b.png", site / "img/b_copy.png")               # exact duplicate
        make_art(3, (500, 400)).save(site / "img/lazy.jpg")
        make_art(4, (400, 300)).save(site / "img/srcset_big.jpg")
        make_art(5, (200, 150)).save(site / "img/srcset_small.jpg")
        make_art(6, (800, 500)).save(site / "img/cssbg.jpg")
        make_art(7, (420, 420)).save(site / "img/page2.jpg")
        make_art(8, (450, 350)).save(site / "img/flaky.jpg")
        Image.new("RGB", (1, 1), "white").save(site / "img/pixel.gif")           # tracking pixel
        make_art(9, (32, 32)).save(site / "img/tiny_icon.png")                   # icon
        (site / "style.css").write_text(".hero{background-image:url('img/cssbg.jpg')}", encoding="utf-8")
        (site / "index.html").write_text("""<html><head><title>t</title>
<link rel="stylesheet" href="style.css"><meta property="og:image" content="img/b.png">
<link rel="next" href="page2.html"></head><body>
<a href="img/a_full.jpg"><img src="img/a_thumb.jpg" width="320" height="240"></a>
<img src="img/b.png"><img src="img/b_copy.png">
<img src="data:image/gif;base64,R0lGODlhAQABAAAAACw=" data-src="img/lazy.jpg">
<img src="img/srcset_small.jpg" srcset="img/srcset_small.jpg 200w, img/srcset_big.jpg 400w">
<img src="img/pixel.gif"><img src="img/tiny_icon.png"><img src="flaky.jpg">
<div class="hero" style="color:red"></div></body></html>""", encoding="utf-8")
        (site / "page2.html").write_text(
            '<html><body><img src="img/page2.jpg"><img src="img/a_full.jpg"></body></html>', encoding="utf-8")

        handler = partial(SiteHandler, directory=str(site))
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def cfg(self, out: Path, **kw) -> CrawlConfig:
        base = dict(urls=[self.base + "/index.html"], out_dir=str(out), mode="static",
                    delay=0, backoff_base=0.02, backoff_max=0.1, retries=3, respect_robots=False)
        base.update(kw)
        return CrawlConfig.from_dict(base)

    def test_full_run_and_resume(self):
        SiteHandler.flaky_hits = 0
        out = self.tmp / "out1"
        s1 = Crawler(self.cfg(out)).run()

        recs = {r["url"].rsplit("/", 1)[-1]: r for r in
                json.loads((out / "download_log.json").read_text(encoding="utf-8"))["records"]}
        files = sorted(p.name for p in (out / "images").iterdir())
        print("\nFILES:", files)
        print({k: v["status"] + ":" + v["reason"] for k, v in recs.items()})

        # kept: a_full (larger replaced thumb), b, lazy, srcset_big, cssbg, page2, flaky(after retries)
        self.assertEqual(len(files), 7, files)
        self.assertEqual(recs["a_full.jpg"]["status"], "downloaded")
        self.assertEqual(recs["a_thumb.jpg"]["status"] in ("replaced", "duplicate"), True)
        # b.png and b_copy.png are byte-identical; threads race, so either may win - but exactly one is kept
        self.assertEqual(sorted([recs["b.png"]["status"], recs["b_copy.png"]["status"]]),
                         ["downloaded", "duplicate"])
        loser = recs["b.png"] if recs["b.png"]["status"] == "duplicate" else recs["b_copy.png"]
        self.assertEqual(loser["reason"], "exact")
        self.assertNotIn("pixel.gif", recs)                            # dropped by URL blocklist, no request made
        self.assertEqual(recs["tiny_icon.png"]["status"], "filtered")  # dropped by size
        self.assertNotIn("srcset_small.jpg", recs)                     # srcset picked the larger one
        self.assertEqual(recs["srcset_big.jpg"]["status"], "downloaded")
        self.assertEqual(recs["cssbg.jpg"]["status"], "downloaded")    # from external CSS
        self.assertEqual(recs["page2.jpg"]["status"], "downloaded")    # via rel=next pagination
        self.assertEqual(recs["flaky.jpg"]["status"], "downloaded")    # 2x 503 then OK
        self.assertGreaterEqual(recs["flaky.jpg"]["attempts"], 3)
        self.assertTrue((out / "download_log.csv").exists())
        self.assertEqual(s1["pages"], 2)

        # ---- second run: everything is in the log => nothing downloaded again
        s2 = Crawler(self.cfg(out)).run()
        self.assertEqual(s2["downloaded"], 0)
        self.assertGreater(s2["skipped"], 5)
        self.assertEqual(len(list((out / "images").iterdir())), 7)

    def test_url_template_and_no_dedupe(self):
        out = self.tmp / "out2"
        cfg = self.cfg(out, urls=[], url_template=self.base + "/page{n}.html",
                       template_start=2, template_end=2, dedupe_similar=False,
                       dedupe_exact=False, follow_pagination=False)
        s = Crawler(cfg).run()
        self.assertEqual(s["pages"], 1)
        self.assertEqual(s["downloaded"], 2)

    def test_parse_srcset_with_commas(self):
        items = parse_srcset("https://c.io/w_300,h_200/x.jpg 300w, https://c.io/w_900,h_600/x.jpg 900w")
        self.assertEqual(items[1], ("https://c.io/w_900,h_600/x.jpg", 900.0))

    def test_extractor_sources(self):
        html = """<img data-src="/l.jpg"><picture><source srcset="/p1.webp 1x, /p2.webp 2x"></picture>
        <div style="background:url(/inline.png)"></div><style>.a{background-image:url("/s.png")}
        @font-face{src:url(/f.woff2)}</style><a href="/big.jpg">x</a><a href="/p/2" class="next">Next</a>"""
        r = extract_page(html, "http://h.test/x/", CrawlConfig())
        urls = {c.url for c in r.candidates}
        self.assertEqual(urls, {"http://h.test/l.jpg", "http://h.test/p2.webp",
                                "http://h.test/inline.png", "http://h.test/s.png", "http://h.test/big.jpg"})
        self.assertEqual(r.next_url, "http://h.test/p/2")


if __name__ == "__main__":
    unittest.main()
