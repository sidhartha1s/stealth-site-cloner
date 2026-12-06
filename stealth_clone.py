"""
Renders the URLs listed in a site's sitemap.xml into local HTML files
using headless Chromium (playwright + playwright-stealth).

Without --capture-assets, CSS/JS links keep pointing at the original origin,
so saved pages render in any browser when online. With it, same-origin assets
are saved alongside the pages for offline local HTTP replay.

Use only on URLs you own, operate, or have permission to render.
"""

import argparse
import asyncio
import hashlib
import json
import re
from html import escape, unescape
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote, urljoin, urlparse

import requests
from defusedxml import ElementTree as ET
from playwright.async_api import async_playwright
from playwright_stealth import Stealth

SITEMAP_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
CONCURRENCY = 3  # parallel browser pages
FETCH_CONCURRENCY = 16  # parallel asset downloads (they share the browser's connections and cookies)
MAX_SITEMAP_BYTES = 25 * 1024 * 1024  # cap per sitemap response
MAX_ASSET_BYTES = 100 * 1024 * 1024  # cap per captured asset
ASSET_TIMEOUT_MS = 300_000  # whole download; Playwright has no per-read timeout, so this is generous for big files
WINDOWS_UNSAFE_CHARS = set('<>:"|?*')
HEAD_RE = re.compile(r"<head\b[^>]*>", re.IGNORECASE)
HEAD_CLOSE_RE = re.compile(r"</head\s*>", re.IGNORECASE)
BASE_RE = re.compile(r"<base\b", re.IGNORECASE)
# src=/href= attributes and CSS url(...); the lookbehind skips JS calls such as measurementUrl(raw).
HTML_URL_RE = re.compile(r"""(?:src|href)=["']([^"']+)["']|(?<![\w$.])url\(["']?([^"')]+)["']?\)""", re.IGNORECASE)
SRCSET_RE = re.compile(r"""srcset=["']([^"']+)["']""", re.IGNORECASE)  # "a.webp 320w, b.webp 640w"
# Script tags dropped before saving: Unity loaders the runtime injects (replaying them loads the build twice)
# and tracking beacons whose endpoints a local server cannot answer.
RUNTIME_ARTIFACT_RES = [
    re.compile(r"""<script\b[^>]*\bsrc=["'][^"']*/?Build/[^"']+\.(?:loader|framework)\.js(?:\?[^"']*)?["'][^>]*>\s*</script>""", re.I),
    re.compile(r"""<script\b[^>]*\bsrc=["'][^"']*(?:cloudflareinsights\.com|snap\.licdn\.com|mtm\.[^"']*/matomo\.js)[^"']*["'][^>]*>\s*</script>""", re.I),
    re.compile(r"""<script\b(?![^>]*\btype=["']application/ld\+json["'])[^>]*>(?:(?!</script>).)*?(?:_linkedin_partner_id|_paq\.push|matomo\.js|snap\.licdn\.com)(?:(?!</script>).)*?</script>""", re.I | re.S),
]
JS_ASSET_RE = re.compile(
    r"""["'`]([A-Za-z0-9_./-]+\.(?:drc|ktx2|wasm|json|exr|png|jpe?g|webp|js|"""
    r"""woff2?|glb|gltf|bin|ogg|mp3|mp4|webm|svg|br|gz|data|symbols|mem))["'`]""", re.IGNORECASE)
ASSET_EXTENSIONS = {"png", "jpg", "jpeg", "webp", "avif", "ktx2", "exr", "svg", "ogg", "mp3", "drc", "json", "woff",
                    "woff2", "wasm", "js", "glb", "gltf", "bin", "css", "mp4", "webm", "br", "gz", "data"}
# Where a bare file name found in a JS bundle is looked for, besides /assets/ (WebGL/Unity build layouts).
GUESS_PREFIXES = {
    **dict.fromkeys(("png", "jpg", "jpeg", "webp", "avif", "ktx2", "exr", "svg"), ["/assets/images/"]),
    **dict.fromkeys(("ogg", "mp3"), ["/assets/audio/"]),
    **dict.fromkeys(("json", "woff", "woff2"), ["/assets/fonts/"]),
    **dict.fromkeys(("wasm", "js"), ["/assets/libs/basis/", "/assets/libs/draco/"]),
    **dict.fromkeys(("glb", "gltf", "bin"), ["/assets/gltf/"]),
    **dict.fromkeys(("br", "gz", "data", "symbols", "mem"), ["/Build/"]),
    "drc": ["/assets/geometries/"],
}


def _normalized_port(parsed) -> int | None:
    """Return the explicit port or the default for http(s)."""
    try:
        if parsed.port is not None:
            return parsed.port
    except ValueError:
        return None
    return {"http": 80, "https": 443}.get(parsed.scheme)


def _same_origin(candidate: str, base_host: str, base_scheme: str, base_port: int) -> bool:
    """Allow only http(s) URLs whose scheme, host, and port match the base."""
    try:
        p = urlparse(candidate)
    except ValueError:
        return False
    return p.scheme in ("http", "https") and p.scheme == base_scheme and p.hostname == base_host \
        and _normalized_port(p) == base_port


def _is_html(content_type: str) -> bool:
    return content_type.split(";", 1)[0].strip().lower() == "text/html"


def _fetch_capped(url: str) -> bytes | None:
    """GET with a hard size cap to avoid runaway sitemap payloads."""
    try:
        with requests.get(url, timeout=20, stream=True) as resp:
            resp.raise_for_status()
            buf = bytearray()
            for chunk in resp.iter_content(chunk_size=64 * 1024):
                buf.extend(chunk)
                if len(buf) > MAX_SITEMAP_BYTES:
                    print(f"  ⚠ {url} exceeded {MAX_SITEMAP_BYTES} bytes — skipped")
                    return None
            return bytes(buf)
    except Exception as e:
        print(f"  ⚠ Could not fetch {url}: {e}")
        return None


def fetch_sitemap_urls(sitemap_url: str, base_host: str, base_scheme: str, base_port: int,
                       seen: set[str] | None = None) -> list[str]:
    """Recursively fetch all page URLs from a sitemap or sitemap index.

    Cross-origin and non-http(s) entries are dropped so a hostile sitemap cannot aim the renderer elsewhere.
    """
    seen = set() if seen is None else seen
    if sitemap_url in seen:
        return []
    seen.add(sitemap_url)
    body = _fetch_capped(sitemap_url)
    if body is None:
        return []
    try:
        root = ET.fromstring(body)
    except ET.ParseError as e:
        print(f"  ⚠ Could not parse {sitemap_url}: {e}")
        return []

    is_index = root.tag.rsplit("}", 1)[-1] == "sitemapindex"
    urls: list[str] = []
    for loc in root.findall(f"{SITEMAP_NS}{'sitemap' if is_index else 'url'}/{SITEMAP_NS}loc"):
        u = (loc.text or "").strip()
        if not u:
            continue
        if not _same_origin(u, base_host, base_scheme, base_port):
            print(f"  ⚠ Skipping cross-origin {'sub-sitemap' if is_index else 'URL'}: {u}")
        elif is_index:
            print(f"  → Sub-sitemap: {u}")
            urls.extend(fetch_sitemap_urls(u, base_host, base_scheme, base_port, seen))
        else:
            urls.append(u)
    return urls


def _sha12(text: str) -> str:
    """Short stable hash used to keep generated file names unique."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _safe_parts(raw_path: str) -> list[str]:
    """Path components that every OS can write: traversal (``..``/``.``), control and Windows-unsafe characters
    dropped, trailing dots/spaces trimmed (Windows would silently drop them), names over 200 bytes shortened."""
    parts = [p.rstrip(". ") for p in raw_path.split("/") if p not in ("..", ".")
             and not any(ord(ch) < 32 or ch in WINDOWS_UNSAFE_CHARS for ch in p)]
    return [_short_name(p) for p in parts if p]


def _short_name(name: str) -> str:
    if len(name.encode("utf-8")) <= 200:
        return name
    suffix = Path(name).suffix if len(Path(name).suffix) <= 16 else ""
    stem = name.encode("utf-8")[:120].decode("utf-8", errors="ignore")
    return f"{stem}__l_{_sha12(name)}{suffix}"


def url_to_path(url: str) -> Path | None:
    """Convert a page URL to a relative file path; None if every component is unsafe."""
    raw = unquote(urlparse(url).path).replace("\\", "/").strip("/")
    if not raw:
        return Path("index.html")
    parts = _safe_parts(raw)
    if not parts:
        return None
    return Path(*parts) if parts[-1].lower().endswith((".html", ".htm")) else Path(*parts) / "index.html"


def url_to_asset_path(url: str) -> Path | None:
    """Convert a same-origin asset URL to a relative output path (query strings get a stable hashed name)."""
    parsed = urlparse(url)
    parts = _safe_parts(unquote(parsed.path).replace("\\", "/"))
    if not parts:
        return None
    return Path(*(query_asset_parts(parts, parsed.query) if parsed.query else parts))


def safe_asset_suffix(name: str) -> str:
    suffix = Path(name).suffix.lower()
    return suffix if suffix[1:] in ASSET_EXTENSIONS and suffix[1:].isalnum() else ""


def query_asset_parts(parts: list[str], query: str) -> list[str]:
    marker = f"__q_{_sha12(query)}"
    suffix = safe_asset_suffix(parts[-1])
    if suffix:
        return [*parts[:-1], f"{parts[-1][:-len(suffix)]}.{marker}{suffix}"]
    # e.g. /_next/image?url=/media/hero.jpg: borrow the extension of a file named in the query
    for _, value in parse_qsl(query, keep_blank_values=True):
        candidate = unquote(value).replace("\\", "/")
        suffix = safe_asset_suffix(urlparse(candidate).path or candidate)
        if suffix:
            break
    return [*parts, f"{marker}{suffix}"]


def origin_base_href(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}/"


# Replayed from file://, root-relative fetch/XHR/Worker URLs would point at the disk; send them to the origin.
REPLAY_PATCH = r"""<script>
(() => {
  const origin = __ORIGIN__;
  const abs = (u) => typeof u === "string" && u.startsWith("/") ? origin + u
    : u instanceof URL && u.protocol === "file:" && u.pathname.startsWith("/") ? origin + u.pathname + u.search + u.hash : u;
  const originalFetch = window.fetch;
  window.fetch = function(input, init) {
    if (typeof input === "string" || input instanceof URL) input = abs(input);
    else if (input instanceof Request && input.url.startsWith("file:///")) {
      const p = new URL(input.url);
      input = new Request(origin + p.pathname + p.search + p.hash, input);
    }
    return originalFetch.call(this, input, init);
  };
  const OriginalWorker = window.Worker;
  window.Worker = function(scriptURL, options) {
    const url = abs(scriptURL);
    try { return new OriginalWorker(url, options); } catch (error) {
      if (typeof url !== "string" || !/^https?:\/\//.test(url)) throw error;
      const src = options && options.type === "module" ? `import ${JSON.stringify(url)};` : `importScripts(${JSON.stringify(url)});`;
      return new OriginalWorker(URL.createObjectURL(new Blob([src], { type: "text/javascript" })), options);
    }
  };
  window.Worker.prototype = OriginalWorker.prototype;
  const originalOpen = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function(method, url, ...rest) { return originalOpen.call(this, method, abs(url), ...rest); };
})();
</script>"""


def inject_base_href(html: str, url: str) -> str:
    """Make root-relative SPA asset fetches work when replayed from file://."""
    head = HEAD_RE.search(html)
    if not head:
        return html
    head_close = HEAD_CLOSE_RE.search(html, head.end())
    if BASE_RE.search(html[head.end():head_close.start() if head_close else len(html)]):
        return html
    base = f'<base href="{escape(origin_base_href(url), quote=True)}">'
    patch = REPLAY_PATCH.replace("__ORIGIN__", json.dumps(origin_base_href(url).rstrip("/")))
    return html[:head.end()] + base + patch + html[head.end():]


def rewrite_same_origin_urls(html: str, url: str) -> str:
    """Rewrite absolute same-origin URLs to root-relative URLs for local HTTP replay."""
    origin = re.escape(origin_base_href(url).rstrip("/"))
    return re.sub(origin + r"(?=[/?#\"'\s<>)]|$)", "", html)  # not https://ex.com.evil.org or :8443


def replace_html_urls(html: str, callback) -> str:
    def replacer(match: re.Match) -> str:
        replacement = callback(unescape(match.group(1) or match.group(2) or ""))
        if replacement is None:
            return match.group(0)
        if match.group(1) is None:
            return f"url({replacement})"
        attr, rest = match.group(0).split("=", 1)
        return f"{attr}={rest[0]}{escape(replacement, quote=True)}{rest[0]}"

    return HTML_URL_RE.sub(replacer, html)


def srcset_urls(value: str) -> list[str]:
    """Every URL in a srcset ("a.webp 320w, b.webp 640w"); commas inside a URL (w_300,h_200/x.jpg) are kept."""
    urls = []
    for token in value.split():
        descriptor = re.match(r"\d+(?:\.\d+)?[wxh](?:,(.*))?$", token)
        url = (descriptor.group(1) if descriptor else token) or ""
        if url := url.rstrip(","):
            urls.append(url)
    return urls


def strip_runtime_artifacts(html: str) -> str:
    for pattern in RUNTIME_ARTIFACT_RES:
        html = pattern.sub("", html)
    return html


class AssetCapture:
    """Saves same-origin assets: what the browser loads, what the final HTML references, and what JS bundles name."""

    def __init__(self, out_dir: Path, base_host: str, base_scheme: str, base_port: int):
        self.out_dir = out_dir.resolve()
        self.base = (base_host, base_scheme, base_port)
        self.request = None  # the browser context's APIRequestContext, set by clone()
        self._fetches: dict[str, asyncio.Task] = {}  # one download per URL per run
        self._claimed: dict[str, str] = {}  # lower-cased output path -> URL saved there
        self._tasks: set[asyncio.Task] = set()
        self._fetch_slots = asyncio.Semaphore(FETCH_CONCURRENCY)
        self.manifest: list[dict[str, str | int]] = []
        self._url_to_path: dict[str, str] = {}  # saved URL -> local href

    def same_origin(self, url: str) -> bool:
        return _same_origin(url, *self.base)

    def target(self, url: str) -> tuple[Path, Path] | None:
        """(relative path, absolute path) for an asset URL, or None if it would land outside out_dir."""
        rel = url_to_asset_path(url)
        if rel is None:
            return None
        out_path = (self.out_dir / rel).resolve()
        return (rel, out_path) if out_path.is_relative_to(self.out_dir) else None

    def attach(self, page) -> None:
        page.on("response", lambda response: self._track(self.save_response(response)))

    def _track(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def save_response(self, response) -> None:
        request = response.request
        content_type = response.headers.get("content-type", "")
        if (request.method != "GET" or response.status != 200 or request.resource_type == "document"
                or _is_html(content_type) or response.url in self._url_to_path or not self.same_origin(response.url)):
            return
        target = self.target(response.url)
        if target is None:
            return
        try:
            body = await response.body()
        except Exception:
            return
        self.save_bytes(response.url, *target, body, content_type)

    def save_bytes(self, url: str, rel: Path, out_path: Path, body: bytes, content_type: str) -> None:
        if not body or url in self._url_to_path:
            return
        # A.png and a.png are one file on Windows/macOS: give the second URL its own name.
        if self._claimed.setdefault(str(out_path).lower(), url) != url:
            rel = rel.with_name(f"{rel.stem}.__c_{_sha12(url)}{rel.suffix}")
            out_path = self.out_dir / rel
        if out_path.is_dir():
            return
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(body)
        self._url_to_path[url] = quote("/" + rel.as_posix())  # "a b.png" must stay one token in url(...)
        self.manifest.append({"url": url, "path": str(rel), "bytes": len(body), "content_type": content_type})

    async def fetch(self, url: str, quiet: bool = False) -> None:
        """Download one asset through the browser context, so the site's cookies and connections are reused.

        Pages share their nav links (which turn out to be HTML), so each URL is downloaded once per run;
        a page that needs a URL another page is already downloading waits for that download to finish.
        """
        if url not in self._fetches:
            self._fetches[url] = asyncio.create_task(self._download(url, quiet))
        await self._fetches[url]

    async def _download(self, url: str, quiet: bool) -> None:
        target = self.target(url)
        if target is None or url in self._url_to_path:
            return
        warn = (lambda why: None) if quiet else (lambda why: print(f"  ⚠ Could not capture asset {url}: {why}"))
        async with self._fetch_slots:
            for attempt in range(2):  # one retry, for network errors only; an HTTP error status is final
                try:
                    resp = await self.request.get(url, timeout=ASSET_TIMEOUT_MS)
                    break
                except Exception as e:
                    if attempt:
                        return warn(e)
            try:  # a bad header, an unreadable body or a file where a folder is needed costs the asset, not the page
                content_type = resp.headers.get("content-type", "")
                if resp.status >= 400:
                    return warn(f"HTTP {resp.status}")
                if _is_html(content_type):
                    return
                if int(resp.headers.get("content-length") or 0) > MAX_ASSET_BYTES or len(body := await resp.body()) > MAX_ASSET_BYTES:
                    print(f"  ⚠ {url} exceeded {MAX_ASSET_BYTES} bytes — skipped")
                    return
                self.save_bytes(url, *target, body, content_type)
            except Exception as e:
                warn(e)

    async def capture_html_references(self, html: str, page_url: str) -> None:
        raws = [m.group(1) or m.group(2) or "" for m in HTML_URL_RE.finditer(html)]
        raws += [u for m in SRCSET_RE.finditer(html) for u in srcset_urls(m.group(1))]
        urls = {urljoin(page_url, raw) for r in raws if (raw := unescape(r)) and not raw.startswith(("data:", "blob:", "#"))}
        await asyncio.gather(*(self.fetch(u) for u in sorted(urls) if self.same_origin(u)))

    async def capture_js_references(self, page_url: str) -> None:
        urls: set[str] = set()
        for item in list(self.manifest):
            if str(item["path"]).lower().endswith(".js"):
                try:
                    body = (self.out_dir / str(item["path"])).read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                for match in JS_ASSET_RE.finditer(body):
                    urls.update(self.candidate_asset_urls(match.group(1), page_url))
        await asyncio.gather(*(self.fetch(u, quiet=True) for u in sorted(urls)))

    def candidate_asset_urls(self, raw: str, page_url: str) -> set[str]:
        """URLs a file name found in a JS string might live at."""
        if raw.startswith(("http://", "https://", "//")):
            absolute = f"{self.base[1]}:{raw}" if raw.startswith("//") else raw
            return {absolute} if self.same_origin(absolute) else set()
        if raw.startswith("/"):
            return {urljoin(page_url, raw)}
        raw = raw.removeprefix("./")
        if raw.startswith("../"):
            return set()
        if raw.startswith(("assets/", "Build/")):
            return {urljoin(page_url, "/" + raw)}
        urls = {urljoin(page_url, prefix + raw) for prefix in ["/assets/", *GUESS_PREFIXES.get(raw.rsplit(".", 1)[-1].lower(), [])]}
        if raw.endswith((".data.br", ".data.gz", ".data")):  # Unity texture-compression variants
            urls.update(urljoin(page_url, "/Build/" + re.sub(r"\.data(\.(?:br|gz))?$", f"{variant}.{kind}\\1", raw))
                        for variant in ("_dxt", "_astc") for kind in ("data", "wasm"))
        return urls

    def prepare_html(self, html: str, page_url: str) -> str:
        def rewrite(raw: str) -> str | None:
            if not raw or raw.startswith(("data:", "blob:", "#")):
                return None
            absolute = urljoin(page_url, raw)
            return self._url_to_path.get(absolute) if self.same_origin(absolute) else None

        return rewrite_same_origin_urls(replace_html_urls(strip_runtime_artifacts(html), rewrite), page_url)

    def write_manifest(self) -> None:
        if self.manifest:
            rows = sorted(self.manifest, key=lambda item: str(item["path"]))
            (self.out_dir / "asset-manifest.json").write_text(json.dumps(rows, indent=2), encoding="utf-8")


async def render_page(page, url: str, out_dir: Path, settle_ms: int, screenshots: bool,
                      asset_capture: AssetCapture | None) -> bool:
    rel = url_to_path(url)
    if rel is None:
        print(f"  ✗ {url} — unsafe path, skipped")
        return False
    out_path = (out_dir / rel).resolve()
    if not out_path.is_relative_to(out_dir.resolve()):
        print(f"  ✗ {url} — path escapes output dir, skipped")
        return False
    out_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(settle_ms)  # let JS settle
        if asset_capture is None:
            html = inject_base_href(await page.content(), url)
        else:
            await asset_capture.drain()
            html = await page.content()
            await asset_capture.capture_html_references(html, url)
            html = asset_capture.prepare_html(html, url)
        out_path.write_text(html, encoding="utf-8")
        if screenshots:
            try:
                await page.screenshot(path=out_path.with_suffix(".png"), timeout=10000)
            except Exception as e:
                print(f"  ⚠ Screenshot failed for {url}: {e}")
        print(f"  ✓ {url}")
        return True
    except Exception as e:
        print(f"  ✗ {url} — {e}")
        return False


async def clone(base_url: str, out_dir: Path, limit: int = 0, settle_ms: int = 2000,
                screenshots: bool = False, capture_assets: bool = False, single_page: bool = False):
    parsed_base = urlparse(base_url)
    if parsed_base.scheme not in ("http", "https") or not parsed_base.hostname:
        raise SystemExit(f"Refusing to render non-http(s) URL: {base_url}")
    if settle_ms < 0:
        raise SystemExit("--settle-ms must be 0 or greater")
    base_port = _normalized_port(parsed_base)
    if base_port is None:
        raise SystemExit(f"Refusing to render URL with invalid port: {base_url}")
    base = (parsed_base.hostname, parsed_base.scheme, base_port)
    out_dir.mkdir(parents=True, exist_ok=True)

    if single_page:
        print("Single-page mode — rendering only the supplied URL.")
        urls = [base_url]
    else:
        sitemap_url = base_url.rstrip("/") + "/sitemap.xml"
        print(f"Fetching sitemap: {sitemap_url}")
        urls = fetch_sitemap_urls(sitemap_url, *base)
        print(f"Found {len(urls)} URLs\n" if urls else "No URLs found in sitemap — falling back to the supplied URL.")
        urls = urls or [base_url]
    if limit > 0:
        urls = urls[:limit]
        print(f"Limiting to first {len(urls)} URLs\n")

    asset_capture = AssetCapture(out_dir, *base) if capture_assets else None
    pending = iter(urls)  # shared by the workers; each pulls the next URL when it is free

    async with Stealth().use_async(async_playwright()) as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context()  # one context: pages and asset fetches share cookies

        async def worker() -> list[bool]:
            page = await context.new_page()
            if asset_capture is not None:
                asset_capture.attach(page)
            results = [await render_page(page, url, out_dir, settle_ms, screenshots, asset_capture) for url in pending]
            await page.close()
            return results

        if asset_capture is not None:
            asset_capture.request = context.request
        batches = await asyncio.gather(*(worker() for _ in range(CONCURRENCY)))
        if asset_capture is not None:
            await asset_capture.drain()
            await asset_capture.capture_js_references(base_url)
            asset_capture.write_manifest()
        await browser.close()

    print(f"\nDone — {sum(sum(b) for b in batches)}/{len(urls)} pages saved to {out_dir}/")
    if asset_capture is not None:
        print(f"Captured {len(asset_capture.manifest)} same-origin assets.")
        print(f"Replay with: cd {out_dir} && python3 -m http.server 8080")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Sitemap-driven page renderer")
    parser.add_argument("url", help="Base URL (e.g. https://example.com/)")
    parser.add_argument("--out", default="./stealth-clone", help="Output directory")
    parser.add_argument("--limit", type=int, default=0, help="Max URLs to render (0 = all)")
    parser.add_argument("--settle-ms", type=int, default=2000, help="Milliseconds to wait after DOMContentLoaded before saving")
    parser.add_argument("--screenshots", action="store_true", help="Also save a viewport PNG next to each rendered HTML file")
    parser.add_argument("--capture-assets", action="store_true", help="Save same-origin runtime assets for local HTTP replay")
    parser.add_argument("--single-page", action="store_true", help="Skip sitemap discovery and render only the supplied URL")
    args = parser.parse_args()
    asyncio.run(clone(args.url, Path(args.out), args.limit, args.settle_ms,
                      args.screenshots, args.capture_assets, args.single_page))
