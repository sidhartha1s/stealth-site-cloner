"""End-to-end: clone the local fixture site through a real headless browser and check every output file.

The fixture server adds a fixed delay per request so slow, one-at-a-time fetching shows up in the run time.
"""
import asyncio
import functools
import json
import tempfile
import threading
import time
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from stealth_clone import clone

FIXTURE = Path(__file__).parent / "fixture_site"
DELAY_S = 0.15
# Served from memory: a file and a folder can't share a name on disk, but URLs can.
VIRTUAL = {"/media/hero": b"hero-image", "/media/hero/x.jpg": b"hero-x-image"}


class FixtureHandler(SimpleHTTPRequestHandler):
    """Serve fixture_site with PORT placeholders filled in and a fixed per-request delay."""

    def log_message(self, *args):
        pass

    def send_head(self):
        self.server.hits.append(self.path)
        time.sleep(DELAY_S)
        if self.path in VIRTUAL:
            body = VIRTUAL[self.path]
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return None
        path = Path(self.translate_path(self.path))
        if path.is_dir():
            path = path / "index.html"
        if path.suffix in (".html", ".xml") and path.is_file():
            body = path.read_text(encoding="utf-8").replace("PORT", str(self.server.server_port)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html" if path.suffix == ".html" else "application/xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return None
        return super().send_head()


def serve_fixture():
    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(FixtureHandler, directory=str(FIXTURE)))
    server.hits = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def run_clone(out, **kwargs):
    """Clone the fixture into out; return (base URL, list of request paths the server saw)."""
    server = serve_fixture()
    base = f"http://127.0.0.1:{server.server_port}/"
    try:
        asyncio.run(clone(base, out, settle_ms=200, **kwargs))
        return base, server.hits
    finally:
        server.shutdown()


class CaptureModeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.out = Path(cls.tmp.name)
        cls.base, cls.hits = run_clone(cls.out, screenshots=True, capture_assets=True)
        cls.files = {p.relative_to(cls.out).as_posix() for p in cls.out.rglob("*") if p.is_file()}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def html(self, rel):
        return (self.out / rel).read_text(encoding="utf-8")

    def test_every_same_origin_sitemap_page_is_saved_with_a_screenshot(self):
        for page in ("index.html", "about/index.html", "blog/post-1/index.html", "legal.html"):
            self.assertIn(page, self.files)
        for shot in ("index.png", "about/index.png", "blog/post-1/index.png", "legal.png"):
            self.assertIn(shot, self.files)

    def test_cross_origin_sitemap_entries_are_skipped(self):
        self.assertFalse(any("other.example" in f or "page/index.html" == f for f in self.files))

    def test_assets_from_browser_html_and_js_scans_are_saved(self):
        expected = {
            "assets/app.js",                    # loaded by the browser
            "assets/images/logo.png",           # <img>
            "assets/images/bg.png",             # inline style url()
            "assets/images/abs.png",            # absolute same-origin URL
            "assets/images/team.png",           # second page only
            "assets/images/post.png",           # third page only
            "media/brochure.webp",              # in HTML but never loaded by the browser
            "assets/images/hidden.png",         # bare filename inside a JS string
            "assets/images/sprite.webp",        # absolute path inside a JS string
            "assets/images/card-320.png",       # srcset sizes the viewport did not pick
            "assets/images/card-1280.png",
        }
        self.assertTrue(expected <= self.files, expected - self.files)
        css = [f for f in self.files if f.startswith("assets/site.") and f.endswith(".css")]
        self.assertEqual(len(css), 1, css)
        self.assertIn("__q_", css[0])

    def test_broken_links_and_html_are_not_saved_as_assets(self):
        self.assertNotIn("missing/photo.jpg", self.files)
        manifest = json.loads(self.html("asset-manifest.json"))
        self.assertFalse([m for m in manifest if m["content_type"].startswith("text/html")])
        self.assertEqual(sorted(m["path"] for m in manifest), [m["path"] for m in manifest])

    def test_links_shared_by_several_pages_are_fetched_once(self):
        # /missing/photo.jpg (404) and /legal.html (a page) are linked from three pages each.
        self.assertEqual(self.hits.count("/missing/photo.jpg"), 1)
        self.assertLessEqual(self.hits.count("/legal.html"), 2)  # once rendered, at most once probed as a link

    def test_an_asset_that_cannot_be_written_does_not_lose_the_page(self):
        # /media/hero is saved as a file, so /media/hero/x.jpg has nowhere to go; legal.html links both.
        self.assertIn("legal.html", self.files)
        self.assertEqual(len({"media/hero", "media/hero/x.jpg"} & self.files), 1)

    def test_pages_sharing_an_html_only_asset_both_point_at_the_saved_copy(self):
        for page in ("about/index.html", "blog/post-1/index.html"):
            html = self.html(page)
            self.assertNotIn("print.css?v=9", html, page)
            self.assertRegex(html, r'href="/assets/print\.__q_[0-9a-f]+\.css"', page)

    def test_saved_html_is_rewritten_for_local_replay(self):
        home = self.html("index.html")
        self.assertNotIn(self.base.rstrip("/"), home)
        css = next(f for f in self.files if f.startswith("assets/site.") and f.endswith(".css"))
        self.assertIn(f'href="/{css}"', home)
        self.assertNotIn("snap.licdn.com", home)
        self.assertNotIn("_linkedin_partner_id", home)
        self.assertIn('<script src="/assets/app.js">', home)  # the site's own script survives tracker stripping
        self.assertIn("rendered by js", home)


class RenderOnlyModeTests(unittest.TestCase):
    def test_pages_get_base_href_and_replay_patch_without_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            base, _ = run_clone(out, single_page=True)
            files = {p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()}
            self.assertEqual(files, {"index.html"})
            home = (out / "index.html").read_text(encoding="utf-8")
            self.assertIn(f'<base href="{base}">', home)

    def test_saved_page_opened_from_disk_still_reaches_the_site(self):
        """The injected replay patch must route root-relative fetch/XHR/Worker calls from file:// to the origin."""
        from playwright.sync_api import sync_playwright

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            server = serve_fixture()
            base = f"http://127.0.0.1:{server.server_port}/"
            try:
                asyncio.run(clone(base, out, settle_ms=200, single_page=True))
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(args=["--allow-file-access-from-files", "--disable-web-security"])
                    page = browser.new_page()
                    page.goto((out / "index.html").resolve().as_uri())
                    # URLs built against location.href point at file:///assets/..., which <base href> does not fix.
                    result = page.evaluate("""async () => {
                        const disk = (p) => new URL(p, location.href);
                        const get = (input) => fetch(input).then(r => r.text()).catch(e => "failed " + e.name);
                        const f = await get(disk("/assets/site.css"));
                        const x = await get(new Request(disk("/assets/app.js").href));
                        const w = await new Promise(ok => { try { const wk = new Worker(disk("/assets/worker.js"));
                            wk.onmessage = e => ok(e.data); wk.onerror = () => ok("worker error"); }
                            catch (e) { ok("threw " + e.name); } });
                        return {f, x, w};
                    }""")
                    browser.close()
            finally:
                server.shutdown()
        self.assertIn("font-family", result["f"])
        self.assertIn("rendered by js", result["x"])
        self.assertEqual(result["w"], "worker ok")


if __name__ == "__main__":
    unittest.main()
