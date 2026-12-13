"""Web UI API tests (stdlib server, no browser needed)."""
from __future__ import annotations

import json
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from imgharvest.webui.server import App, Handler
from tests.test_static import make_art


class Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


class UITest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        site = cls.tmp / "site"
        (site / "img").mkdir(parents=True)
        for i in range(3):
            make_art(50 + i * 11).save(site / f"img/p{i}.jpg", quality=90)
        (site / "index.html").write_text("".join(f'<img src="img/p{i}.jpg">' for i in range(3)), encoding="utf-8")
        cls.site = ThreadingHTTPServer(("127.0.0.1", 0), partial(Quiet, directory=str(site)))
        threading.Thread(target=cls.site.serve_forever, daemon=True).start()
        cls.site_url = f"http://127.0.0.1:{cls.site.server_address[1]}/index.html"

        cls.app = App(str(cls.tmp / "downloads"), token="secret")
        cls.ui = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.ui.app = cls.app
        threading.Thread(target=cls.ui.serve_forever, daemon=True).start()
        cls.u = f"http://127.0.0.1:{cls.ui.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.site.shutdown(); cls.ui.shutdown(); cls.site.server_close(); cls.ui.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def req(self, path, data=None, token="secret", ctype="application/json"):
        h = {"X-Token": token} if token else {}
        body = None
        if data is not None:
            body = json.dumps(data).encode()
            h["Content-Type"] = ctype
        r = urllib.request.Request(self.u + path, data=body, headers=h)
        try:
            with urllib.request.urlopen(r, timeout=20) as resp:
                return resp.status, resp.read(), resp.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers

    def test_flow(self):
        # auth
        self.assertEqual(self.req("/api/info", token="")[0], 401)
        self.assertEqual(self.req("/api/info", token="wrong")[0], 401)
        code, body, hdr = self.req("/?token=secret", token="")
        self.assertEqual(code, 200); self.assertIn(b"ImgHarvest", body)
        self.assertIn("ih_token=secret", hdr.get("Set-Cookie", ""))
        # CSRF guard: non-JSON content-type rejected
        self.assertEqual(self.req("/api/jobs", {"urls": "x"}, ctype="text/plain")[0], 415)
        # validation errors are readable
        code, body, _ = self.req("/api/jobs", {"urls": "", "mode": "static"})
        self.assertEqual(code, 400); self.assertIn("URL", json.loads(body)["error"])
        # start a job (checkbox/number strings like the form sends them)
        code, body, _ = self.req("/api/jobs", {
            "urls": self.site_url, "mode": "static", "folder": "my test/../x", "min_kb": "1",
            "delay": "0", "respect_robots": False, "workers": "4"})
        self.assertEqual(code, 200, body)
        job = json.loads(body)
        fld = job["folder"]       # slashes neutralised: a single path component that stays inside the root
        self.assertEqual(Path(fld).name, fld); self.assertNotIn(fld, ("", ".", ".."))
        (self.app.root / fld).resolve().relative_to(self.app.root)
        for _ in range(100):
            jobs = json.loads(self.req("/api/jobs")[1])
            if jobs[0]["status"] not in ("queued", "running"):
                break
            time.sleep(0.1)
        self.assertEqual(jobs[0]["status"], "done", jobs[0])
        self.assertEqual(jobs[0]["stats"]["downloaded"], 3)
        # library
        folders = json.loads(self.req("/api/folders")[1])
        self.assertEqual(folders[0]["images"], 3)
        name = folders[0]["name"]
        imgs = json.loads(self.req(f"/api/folders/{name}/images?limit=2")[1])
        self.assertEqual((imgs["total"], len(imgs["items"])), (3, 2))
        f = imgs["items"][0]["file"]
        code, body, hdr = self.req(f"/thumb/{name}/{f}")
        self.assertEqual((code, hdr["Content-Type"]), (200, "image/jpeg"))
        self.assertEqual(self.req(f"/files/{name}/images/{f}")[0], 200)
        code, body, _ = self.req(f"/api/folders/{name}/zip")
        self.assertEqual(code, 200); self.assertTrue(body.startswith(b"PK"))
        self.assertEqual(self.req(f"/api/folders/{name}/log.csv")[0], 200)
        # path traversal blocked
        for bad in (f"/files/{name}/..%2F..%2Fsecret", f"/files/..%2F/x", "/api/folders/..%2F/images"):
            self.assertIn(self.req(bad)[0], (400, 404), bad)
        # same folder again -> resume: nothing new downloaded
        code, body, _ = self.req("/api/jobs", {"urls": self.site_url, "mode": "static", "folder": "my test/../x",
                                               "delay": "0", "respect_robots": False})
        self.assertEqual(code, 200)
        for _ in range(100):
            jobs = json.loads(self.req("/api/jobs")[1])
            if jobs[0]["status"] not in ("queued", "running"):
                break
            time.sleep(0.1)
        self.assertEqual(jobs[0]["stats"]["downloaded"], 0)
        self.assertEqual(jobs[0]["stats"]["skipped"], 3)


if __name__ == "__main__":
    unittest.main()
