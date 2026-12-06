"""Property tests: every bug this cloner has had, and every invariant it relies on, checked on generated inputs.

Each test names the bug or invariant it guards. Run: python -m pytest tests (needs requirements-dev.txt).
"""
import asyncio
import random
import re
import string
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote, unquote, urlparse

from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

import stealth_clone as sc

BASE = "https://ex.com"
settings.register_profile("clone", max_examples=400, deadline=None,
                          suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture])
settings.load_profile("clone")

# Path segments mixing normal names with every awkward thing a URL path can carry.
segment = st.one_of(
    st.text(string.ascii_letters + string.digits + "-_.", min_size=1, max_size=12),
    st.sampled_from(["..", ".", "%2e%2e", "..%2f", "%5c..", "a\\..\\b", "C:", "con", "x.", "x ", "%00", "a:b",
                     "a*b", "日本", "हिंदी", "%20", "100%25", "q?x", "#f", "A.PNG", "x" * 300]),
    st.text(min_size=1, max_size=8),
)
url_path = st.lists(segment, max_size=6).map(lambda parts: "/" + "/".join(parts))
query = st.text(string.ascii_letters + string.digits + "=&%./:-_", max_size=40)
extension = st.sampled_from(sorted(sc.ASSET_EXTENSIONS))


def inside(out: Path, rel: Path) -> bool:
    return (out / rel).resolve().is_relative_to(out.resolve())


class PathInvariants(unittest.TestCase):
    """Invariant: no URL can make the cloner write outside --out (bug history: traversal, %2e, \\ separators)."""

    @given(url_path, query)
    def test_page_and_asset_paths_stay_inside_the_output_dir(self, path, q):
        url = BASE + path + ("?" + q if q else "")
        with tempfile.TemporaryDirectory() as tmp:
            for rel in (sc.url_to_path(url), sc.url_to_asset_path(url)):
                if rel is not None:
                    self.assertFalse(rel.is_absolute() or rel.anchor, rel)
                    self.assertNotIn("..", rel.parts)
                    self.assertTrue(inside(Path(tmp), rel), rel)

    @given(url_path)
    def test_every_path_component_is_writable(self, path):
        """Counterexample found: a 300-character segment raised OSError, losing the page or asset."""
        rel = sc.url_to_asset_path(BASE + path)
        assume(rel is not None)
        self.assertTrue(all(len(p.encode("utf-8")) <= 200 for p in rel.parts), rel)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.is_dir():
                target.write_bytes(b"x")

    @given(st.text(string.ascii_lowercase, min_size=1, max_size=8), extension, query, query)
    def test_query_variants_never_collide_and_keep_their_extension(self, stem, ext, q1, q2):
        """Bug history: app.js?v=1 and app.js?v=2 overwrote each other."""
        assume(q1 != q2 and q1 and q2)
        a = sc.url_to_asset_path(f"{BASE}/assets/{stem}.{ext}?{q1}")
        b = sc.url_to_asset_path(f"{BASE}/assets/{stem}.{ext}?{q2}")
        self.assertNotEqual(a, b)
        self.assertEqual((a.parent, a.suffix), (Path("assets"), "." + ext))

    @given(st.text(string.ascii_lowercase, min_size=1, max_size=8), extension)
    def test_image_optimizer_urls_borrow_the_source_extension(self, stem, ext):
        """Bug history: /_next/image?url=/media/hero.jpg was saved without an extension."""
        rel = sc.url_to_asset_path(f"{BASE}/_next/image?url={quote('/media/' + stem + '.' + ext, safe='')}&w=640")
        self.assertEqual(rel.suffix, "." + ext)


class OriginInvariants(unittest.TestCase):
    hosts = st.text(string.ascii_lowercase, min_size=1, max_size=6).map(lambda h: h + ".com")

    @given(st.sampled_from(["https", "http", "ftp", ""]), st.sampled_from(["ex.com", "EX.com", "ex.com.evil.org", "xex.com", ""]),
           st.sampled_from(["", ":443", ":8443", ":80", ":x"]), st.text(max_size=12))
    def test_same_origin_accepts_exactly_the_base_and_never_raises(self, scheme, host, port, rest):
        url = f"{scheme}://{host}{port}/{rest}" if scheme else f"{host}{port}/{rest}"
        expected = scheme == "https" and host.lower() == "ex.com" and port in ("", ":443")
        self.assertEqual(sc._same_origin(url, "ex.com", "https", 443), expected, url)

    @given(st.sampled_from([".evil.org", "-cdn.net", ":8443", "evil.com"]), url_path)
    def test_rewrite_leaves_cross_origin_urls_alone(self, tail, path):
        """Counterexample found: https://ex.com.evil.org/x was rewritten to .evil.org/x."""
        foreign = f"https://ex.com{tail}{path}" if not tail.startswith("evil") else f"https://{tail}{path}"
        html = f'<a href="{foreign}">x</a><img src="{BASE}/logo.png">'
        out = sc.rewrite_same_origin_urls(html, BASE + "/")
        self.assertIn(f'href="{foreign}"', out)
        self.assertIn('src="/logo.png"', out)

    @given(st.sampled_from(['"', "'", ")", " ", "", "/x", "?q=1", "#top"]))
    def test_rewrite_still_turns_same_origin_urls_root_relative(self, after):
        out = sc.rewrite_same_origin_urls(f"a {BASE}{after}", BASE + "/")
        self.assertEqual(out, f"a {after}")

    @given(st.text(string.ascii_letters + "./_-", min_size=1, max_size=30))
    def test_js_name_guesses_never_leave_the_origin(self, raw):
        cap = sc.AssetCapture(Path("."), "ex.com", "https", 443)
        for u in cap.candidate_asset_urls(raw, BASE + "/page/"):
            self.assertTrue(sc._same_origin(u, "ex.com", "https", 443), u)

    @given(st.text(string.ascii_lowercase, min_size=1, max_size=8), st.sampled_from([".data", ".data.br", ".data.gz"]))
    def test_unity_data_files_get_both_texture_variants(self, stem, ext):
        """Bug history: Unity DXT/ASTC .data.br and .wasm.br variants were missing from clones."""
        cap = sc.AssetCapture(Path("."), "ex.com", "https", 443)
        urls = cap.candidate_asset_urls(stem + ext, BASE + "/")
        tail = ext.removeprefix(".data")
        for variant in ("_dxt", "_astc"):
            self.assertIn(f"{BASE}/Build/{stem}{variant}.data{tail}", urls)
            self.assertIn(f"{BASE}/Build/{stem}{variant}.wasm{tail}", urls)


html_text = st.text(string.ascii_letters + string.digits + " <>/=\"'.;:(){}", max_size=40)


class HtmlInvariants(unittest.TestCase):
    @given(st.lists(st.tuples(st.sampled_from(["plain", "tracker", "ldjson"]), html_text), max_size=6))
    def test_stripping_trackers_removes_only_tracker_scripts(self, blocks):
        """Counterexample found: a tracker after a normal script deleted everything between them."""
        parts, keep, drop = [], [], []
        for i, (kind, text) in enumerate(blocks):
            text = text.replace("<", "").replace(">", "")
            marker = f"MARK{i}X"
            if kind == "tracker":
                parts.append(f"<script>{marker} _paq.push({text!r})</script>")
                drop.append(marker)
            elif kind == "ldjson":
                parts.append(f'<script type="application/ld+json">{marker} _paq.push(1)</script>')
                keep.append(marker)
            else:
                parts.append(f"<script>{marker}({text!r})</script><p>{marker}p</p>")
                keep.append(marker)
        out = sc.strip_runtime_artifacts("".join(parts))
        for m in keep:
            self.assertIn(m, out)
        for m in drop:
            self.assertNotIn(m, out)
        self.assertEqual(sc.strip_runtime_artifacts(out), out)

    @given(st.from_regex(r"[A-Za-z_$][A-Za-z0-9_$]{0,8}", fullmatch=True), st.text(string.ascii_lowercase + ".", min_size=1, max_size=10))
    def test_js_calls_ending_in_url_are_not_css_references(self, ident, arg):
        """Bug found in the rewrite review: measurementUrl(raw) was fetched as an asset."""
        assume(not ident.lower().endswith("url") or len(ident) > 3)
        refs = [m.group(2) for m in sc.HTML_URL_RE.finditer(f"<script>{ident}url({arg}); a.url({arg})</script>")]
        self.assertEqual([r for r in refs if r], [])
        self.assertEqual([m.group(2) for m in sc.HTML_URL_RE.finditer(f"<i style=\"background:url({arg})\">")], [arg])

    @given(st.lists(st.text(string.ascii_letters + string.digits + "/_.,-", min_size=1, max_size=20)
                    .filter(lambda u: not u.startswith(",") and not u.endswith(",") and not re.match(r"\d", u)),
                    min_size=1, max_size=5),
           st.lists(st.sampled_from(["", " 320w", " 2x", " 1.5x"]), min_size=5, max_size=5),
           st.sampled_from([", ", ",", " , "]))
    def test_srcset_lists_every_url_exactly(self, urls, descriptors, sep):
        """Bug history: only the srcset size the viewport loaded was saved, so clones varied run to run."""
        assume(sep != "," or all(descriptors[: len(urls) - 1]))  # "a.jpg,b.jpg" without descriptors is one URL
        value = sep.join(u + d for u, d in zip(urls, descriptors))
        self.assertEqual(sc.srcset_urls(value), urls)

    @given(html_text)
    def test_base_injection_is_idempotent(self, body):
        html = f"<html><head><title>{body}</title></head><body>{body}</body></html>"
        once = sc.inject_base_href(html, BASE + "/p")
        self.assertEqual(sc.inject_base_href(once, BASE + "/p"), once)
        self.assertEqual(once.count("<base "), 1)

    @given(html_text)
    def test_url_replacement_with_no_answer_changes_nothing(self, body):
        html = f'<a href="/x">{body}</a><img src="/y.png"><i style="background:url(/z.png)">'
        self.assertEqual(sc.replace_html_urls(html, lambda raw: None), html)

    @given(st.text(string.ascii_letters + string.digits + " %#&+()'日本हिं-_", min_size=1, max_size=15), extension)
    def test_rewritten_links_lead_back_to_the_saved_file(self, name, ext):
        """Counterexample found: url(/a b.png) and src="/100%.png" broke under local replay."""
        assume("/" not in name and name.strip(". ") == name)
        with tempfile.TemporaryDirectory() as tmp:
            cap = sc.AssetCapture(Path(tmp), "ex.com", "https", 443)
            url = f"{BASE}/assets/{quote(name)}.{ext}"
            target = cap.target(url)
            assume(target is not None)
            cap.save_bytes(url, *target, b"data", "x/y")
            out = cap.prepare_html(f'<img src="/assets/{quote(name)}.{ext}"><i style="background:url(/assets/{quote(name)}.{ext})">', BASE + "/")
            for ref in re.findall(r'src="([^"]+)"|url\(([^)]+)\)', out):
                ref = ref[0] or ref[1]
                self.assertNotIn(" ", ref)
                self.assertTrue((Path(tmp) / unquote(ref).lstrip("/")).is_file(), ref)


class SaveInvariants(unittest.TestCase):
    @given(st.lists(st.tuples(st.sampled_from(["a.png", "A.png", "a.PNG", "b.css", "x.", "x", "logo.png"]),
                              st.binary(min_size=1, max_size=8)), max_size=8))
    def test_assets_that_differ_only_in_case_or_trailing_dots_keep_their_own_bytes(self, items):
        """Counterexample found: on Windows/macOS A.png overwrote a.png."""
        with tempfile.TemporaryDirectory() as tmp:
            cap = sc.AssetCapture(Path(tmp), "ex.com", "https", 443)
            expected = {}
            for name, body in items:
                url = f"{BASE}/{quote(name)}"
                if url in expected:
                    continue
                cap.save_bytes(url, *cap.target(url), body, "x/y")
                expected[url] = body
            paths = [m["path"] for m in cap.manifest]
            self.assertEqual(len(paths), len({p.lower().rstrip(". ") for p in paths}))
            for m in cap.manifest:
                self.assertEqual((Path(tmp) / m["path"]).read_bytes(), expected[m["url"]])


class FetchInvariants(unittest.TestCase):
    """Bug history: shared links re-fetched per page (slow); a race left pages pointing at live URLs;
    one bad asset crashed the page. Invariants: each URL downloaded once, callers see the saved path,
    fetch never raises."""

    @given(st.lists(st.sampled_from([f"/f{i}.{e}" for i in range(6) for e in ("png", "css")] + ["/page/", "/boom.js", "/dir", "/dir/x.png"]),
                    min_size=1, max_size=30), st.integers(0, 2**32 - 1))
    def test_concurrent_fetches(self, paths, seed):
        rng = random.Random(seed)
        calls = {}

        class Resp:
            def __init__(self, path):
                self.status = 404 if path.endswith("4.png") else 200
                self.headers = {"content-type": "text/html" if path.endswith("/") else "image/png"}
                self.path = path

            async def body(self):
                await asyncio.sleep(rng.random() / 500)
                if self.path == "/boom.js":
                    raise RuntimeError("body lost")
                return b"bytes:" + self.path.encode()

        class Request:
            async def get(self, url, timeout):
                path = urlparse(url).path
                calls[path] = calls.get(path, 0) + 1
                await asyncio.sleep(rng.random() / 200)
                if path == "/f5.css" and calls[path] == 1:
                    raise ConnectionError("reset once")
                return Resp(path)

        async def scenario(tmp):
            cap = sc.AssetCapture(Path(tmp), "ex.com", "https", 443)
            cap.request = Request()
            seen_after = []

            async def caller(path):
                await asyncio.sleep(rng.random() / 300)
                await cap.fetch(BASE + path, quiet=True)
                seen_after.append((path, BASE + path in cap._url_to_path))

            await asyncio.gather(*(caller(p) for p in paths))
            return cap, seen_after

        with tempfile.TemporaryDirectory() as tmp, mock.patch("builtins.print"):
            cap, seen_after = asyncio.run(scenario(tmp))
        for path, count in calls.items():
            self.assertLessEqual(count, 2 if path == "/f5.css" else 1, path)
        saved = {urlparse(u).path for u in cap._url_to_path}
        for path, visible in seen_after:  # a caller returns only once a successful download is recorded
            if path in saved:
                self.assertTrue(visible, path)
        self.assertNotIn("/page/", saved)
        self.assertNotIn("/f4.png", saved)
        self.assertNotIn("/boom.js", saved)
        if "/f5.css" in paths:
            self.assertIn("/f5.css", saved)


class SitemapInvariants(unittest.TestCase):
    @given(st.lists(st.tuples(st.sampled_from(["https://ex.com", "https://evil.com", "http://ex.com", "https://ex.com:8443"]),
                              st.integers(0, 4), st.booleans()), max_size=12))
    def test_only_same_origin_pages_and_each_sitemap_fetched_once(self, entries):
        """Bug history: a hostile sitemap could aim the renderer at other hosts; sitemap indexes can loop."""
        docs = {}
        for i in range(5):
            locs = [(o, n, is_index) for (o, n, is_index) in entries if n == i]
            index = any(is_index for _, _, is_index in locs)
            tag = "sitemap" if index else "url"
            body = "".join(f"<{tag}><loc>{o}/{'sm' if index else 'p'}{n}.xml</loc></{tag}>" for o, n, _ in locs)
            root = "sitemapindex" if index else "urlset"
            docs[f"https://ex.com/sm{i}.xml"] = f'<{root} xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{body}</{root}>'.encode()
        fetched = []

        def fake_fetch(url):
            fetched.append(url)
            return docs.get(url)

        with mock.patch.object(sc, "_fetch_capped", fake_fetch), mock.patch("builtins.print"):
            urls = sc.fetch_sitemap_urls("https://ex.com/sm0.xml", "ex.com", "https", 443)
        self.assertTrue(all(sc._same_origin(u, "ex.com", "https", 443) for u in urls), urls)
        self.assertEqual(len(fetched), len(set(fetched)))


if __name__ == "__main__":
    unittest.main()
