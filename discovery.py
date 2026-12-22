"""Automatic API discovery for a JavaScript-rendered library site.

The source is a single-page application: the HTML served to
plain HTTP clients is an empty shell and all data (categories, book lists,
book metadata, EPUB links) is loaded from a JSON backend by the browser.

Rather than hardcoding backend URLs (which change), this module discovers
them automatically, in three escalating stages:

1. **Static bundle scan** (requests only, fast):
   download index.html, extract every ``<script src>`` bundle, and regex-scan
   the JavaScript for API base URLs and endpoint paths.

2. **Endpoint probing**:
   combine discovered bases/paths with a list of conventional REST layouts
   (``/api/categories``, ``/api/v1/sections`` ...) and probe them, keeping the
   first that returns a JSON list of categories.

3. **Playwright network sniffing** (only if 1-2 fail):
   render the site in a real headless browser, record every JSON XHR/fetch it
   makes, and classify the URLs. This is the only place a browser is used;
   all crawling and downloading afterwards is plain aiohttp.

The result is cached in ``api_map.json`` so discovery runs once.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlparse

import requests

import config
from logger import error_log
from robots import RobotsError, RobotsGate
from utils import atomic_write_json, load_json

# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class ApiMap:
    """Resolved backend endpoints. ``{id}`` and ``{page}`` are format slots."""

    api_base: str
    categories_url: str
    category_books_url: str  # expects {id} and {page}
    book_url: str            # expects {id}
    discovered_via: str = "unknown"
    extra_urls: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "api_base": self.api_base,
            "categories_url": self.categories_url,
            "category_books_url": self.category_books_url,
            "book_url": self.book_url,
            "discovered_via": self.discovered_via,
            "extra_urls": self.extra_urls,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "ApiMap":
        return cls(
            api_base=data["api_base"],
            categories_url=data["categories_url"],
            category_books_url=data["category_books_url"],
            book_url=data["book_url"],
            discovered_via=data.get("discovered_via", "cache"),
            extra_urls=data.get("extra_urls", []),
        )


# ---------------------------------------------------------------------------
# Heuristics
# ---------------------------------------------------------------------------

_SCRIPT_RE = re.compile(r'<script[^>]+src=["\']([^"\']+)["\']', re.I)
_PRELOAD_RE = re.compile(r'<link[^>]+href=["\']([^"\']+\.js)["\']', re.I)
_ABS_URL_RE = re.compile(r'https?://[A-Za-z0-9.\-]+(?:/[A-Za-z0-9_\-./%]*)?')
_BASEURL_RE = re.compile(r'baseURL\s*[:=]\s*["\']([^"\']+)["\']')
_API_PATH_RE = re.compile(r'["\'](/?api/[A-Za-z0-9_\-/]{2,60})["\']')
_ENDPOINT_WORD_RE = re.compile(
    r'["\'](/?[A-Za-z0-9_\-/]*(?:categor|section|book|epub|download)'
    r'[A-Za-z0-9_\-/]*)["\']', re.I,
)

# Conventional REST layouts to try when combining bases and paths.
# The first entries are the layouts verified against a live source (2026-07).
_CATEGORY_PATHS = [
    "api/guest/categorytree?filter[categoryname]=",
    "api/categories", "api/v1/categories", "api/sections", "api/v1/sections",
    "api/category", "categories", "sections", "api/get-categories",
    "api/all-categories", "api/home", "api/library",
]
_BOOKS_PATH_TEMPLATES = [
    "api/guest/book?filter[categories.categoryid]={id}&sort=bookname&page={page}",
    "api/categories/{id}/books?page={page}",
    "api/category/{id}/books?page={page}",
    "api/categories/{id}?page={page}",
    "api/category/{id}?page={page}",
    "api/books?category_id={id}&page={page}",
    "api/books?category={id}&page={page}",
    "api/section/{id}/books?page={page}",
    "api/sections/{id}?page={page}",
    "api/get-books/{id}?page={page}",
    "api/category-books/{id}?page={page}",
]
_BOOK_PATH_TEMPLATES = [
    "api/guest/book/{id}",
    "api/books/{id}", "api/book/{id}", "api/get-book/{id}",
    "api/book-info/{id}", "api/read-book/{id}", "api/show-book/{id}",
]


_ID_KEYS = ("categoryid", "bookid", "id", "_id", "category_id", "cat_id", "book_id")
_robots = RobotsGate()


def _first_id(items: list[Any]) -> Any:
    """Return the id of the first item, whatever the backend calls it."""
    if not items or not isinstance(items[0], dict):
        return None
    return next((items[0][k] for k in _ID_KEYS if k in items[0]), None)


def _site_domain(host: str) -> str:
    """Return the last two labels of *host* (www.a.org -> a.org)."""
    return ".".join(host.lower().split(".")[-2:])


def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update(config.HEADERS)
    return s


def _get(sess: requests.Session, url: str) -> requests.Response | None:
    """Polite GET: robots.txt first, then the configured delay."""
    try:
        _robots.check(url)
        time.sleep(max(config.REQUEST_INTERVAL, _robots.crawl_delay(url)))
        return sess.get(url, timeout=config.TIMEOUT, allow_redirects=True)
    except RobotsError as exc:
        error_log.info(f"\n[ERROR]\ndiscovery\n{url}\n{exc}\n")
        return None
    except requests.RequestException:
        return None


def _json_of(resp: requests.Response | None) -> Any:
    if resp is None or resp.status_code != 200:
        return None
    ctype = resp.headers.get("Content-Type", "")
    if "json" not in ctype and not resp.text.lstrip().startswith(("{", "[")):
        return None
    try:
        return resp.json()
    except ValueError:
        return None


def _extract_list(data: Any) -> list[Any] | None:
    """Unwrap common envelopes: [], {data: []}, {categories: []} ..."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("data", "categories", "sections", "items", "results", "books"):
            inner = data.get(key)
            if isinstance(inner, list):
                return inner
            if isinstance(inner, dict) and isinstance(inner.get("data"), list):
                return inner["data"]
    return None


def _looks_like_categories(data: Any) -> bool:
    """A categories payload: a list of dicts with id + Arabic-ish name."""
    items = _extract_list(data)
    if not items or not isinstance(items[0], dict):
        return False
    sample = items[0]
    has_id = any(k in sample for k in _ID_KEYS)
    has_name = any(k in sample for k in ("name", "title", "name_ar", "label"))
    if not has_name:
        # Unknown key names: accept any short non-URL string value.
        has_name = any(
            isinstance(v, str) and 1 < len(v) < 120 and not v.startswith("http")
            for v in sample.values()
        )
    return has_id and has_name and len(items) >= 3


def _looks_like_books(data: Any) -> bool:
    """A books payload: list of dicts that mention a title/book name."""
    items = _extract_list(data)
    if not items or not isinstance(items[0], dict):
        return False
    sample = items[0]
    return any(k in sample for k in ("bookname", "title", "name", "book_name", "book_title"))


# ---------------------------------------------------------------------------
# Stage 1: static bundle scan
# ---------------------------------------------------------------------------


def _scan_bundles(sess: requests.Session) -> tuple[set[str], set[str]]:
    """Return (candidate API bases, candidate endpoint paths) from JS bundles."""
    bases: set[str] = set()
    paths: set[str] = set()

    resp = _get(sess, config.BASE_URL + "/")
    if resp is None:
        return bases, paths
    html = resp.text

    script_urls = {
        urljoin(config.BASE_URL + "/", m)
        for m in _SCRIPT_RE.findall(html) + _PRELOAD_RE.findall(html)
    }
    for url in sorted(script_urls):
        r = _get(sess, url)
        if r is None or r.status_code != 200:
            continue
        js = r.text
        for m in _BASEURL_RE.findall(js):
            if m.startswith("http"):
                bases.add(m.rstrip("/"))
            else:
                paths.add(m.strip("/"))
        for m in _ABS_URL_RE.findall(js):
            host = urlparse(m).netloc.lower()
            if _site_domain(host) == _site_domain(urlparse(config.BASE_URL).netloc) or "api" in host.split(".")[0]:
                bases.add(m.split("?")[0].rstrip("/"))
        for m in _API_PATH_RE.findall(js):
            paths.add(m.strip("/"))
        for m in _ENDPOINT_WORD_RE.findall(js):
            cleaned = m.strip("/")
            if 2 <= len(cleaned) <= 60 and "//" not in cleaned:
                paths.add(cleaned)
    return bases, paths


# ---------------------------------------------------------------------------
# Stage 2: probing
# ---------------------------------------------------------------------------


def _probe(sess: requests.Session, bases: set[str], paths: set[str]) -> ApiMap | None:
    """Try base+path combinations until a working category endpoint is found,
    then resolve the books and book-detail endpoints from the same base."""
    # Order: pinned config base, discovered bases, conventional guesses.
    ordered_bases: list[str] = []
    if config.API_BASE_URL:
        ordered_bases.append(config.API_BASE_URL.rstrip("/"))
    ordered_bases += sorted(b for b in bases if b not in ordered_bases)
    domain = _site_domain(urlparse(config.BASE_URL).netloc)
    for guess in (config.BASE_URL, f"https://api.{domain}",
                  f"https://{domain}", f"https://backend.{domain}"):
        g = guess.rstrip("/")
        if g not in ordered_bases:
            ordered_bases.append(g)

    cat_paths = list(dict.fromkeys(
        [p for p in paths if re.search(r"categor|section", p, re.I)]
        + _CATEGORY_PATHS
    ))

    for base in ordered_bases:
        for path in cat_paths:
            url = f"{base}/{path.lstrip('/')}"
            data = _json_of(_get(sess, url))
            if not _looks_like_categories(data):
                continue
            # Found categories -- now find a working books endpoint.
            items = _extract_list(data) or []
            first_id = _first_id(items)
            if first_id is None:
                continue
            books_tpl = _resolve_books_endpoint(sess, base, paths, first_id)
            if books_tpl is None:
                continue
            listing = _json_of(_get(sess, books_tpl.format(id=first_id, page=1)))
            book_tpl = _resolve_book_endpoint(
                sess, base, _first_id(_extract_list(listing) or []))
            return ApiMap(
                api_base=base,
                categories_url=url,
                category_books_url=books_tpl,
                book_url=book_tpl or f"{base}/api/books/{{id}}",
                discovered_via="probe",
            )
    return None


def _resolve_books_endpoint(
    sess: requests.Session, base: str, paths: set[str], sample_id: Any
) -> str | None:
    dynamic = [
        p + ("?page={page}" if "?" not in p else "&page={page}")
        for p in paths
        if re.search(r"book", p, re.I) and "{" not in p
    ]
    templates = list(dict.fromkeys(_BOOKS_PATH_TEMPLATES + dynamic))
    for tpl in templates:
        try:
            path = tpl.format(id=sample_id, page=1)
        except (KeyError, IndexError):
            continue
        url = f"{base}/{path.lstrip('/')}"
        if _looks_like_books(_json_of(_get(sess, url))):
            return f"{base}/{tpl.lstrip('/')}"
    return None


def _resolve_book_endpoint(
    sess: requests.Session, base: str, sample_book_id: Any
) -> str | None:
    """Find the book-detail route using a book id taken from a real listing."""
    if sample_book_id is None:
        return None
    for tpl in _BOOK_PATH_TEMPLATES:
        url = f"{base}/{tpl.format(id=sample_book_id).lstrip('/')}"
        if isinstance(_json_of(_get(sess, url)), dict):
            return f"{base}/{tpl.lstrip('/')}"
    return None


# ---------------------------------------------------------------------------
# Stage 3: Playwright network sniffing (last resort)
# ---------------------------------------------------------------------------


def _sniff_with_playwright() -> ApiMap | None:
    """Render the SPA headlessly and record the JSON endpoints it calls.

    Requires ``pip install playwright`` and ``playwright install chromium``.
    Used only when static discovery fails; the crawler itself never needs a
    browser afterwards. Everything observed is dumped to discovery_debug.json
    so a failed run can be diagnosed.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        error_log.info(
            "\n[ERROR]\ndiscovery\n-\nStatic API discovery failed and Playwright "
            "is not installed. Run: pip install playwright && playwright install chromium\n"
        )
        return None

    try:
        _robots.check(config.BASE_URL + "/")
    except RobotsError as exc:
        error_log.info(f"\n[ERROR]\ndiscovery\n-\n{exc}\n")
        return None

    import json as _json

    seen: dict[str, Any] = {}
    all_requests: list[str] = []

    def on_response(resp: Any) -> None:
        try:
            url = resp.url
            all_requests.append(f"{resp.status} {url}")
            # Skip obvious static assets; try JSON on everything else, even
            # when the server mislabels the content type.
            if re.search(r"\.(js|css|png|jpe?g|svg|gif|woff2?|ttf|ico|webp)(\?|$)",
                         url, re.I):
                return
            try:
                seen[url] = resp.json()
            except Exception:  # noqa: BLE001
                body = resp.text()
                if body and body.lstrip()[:1] in ("{", "["):
                    seen[url] = _json.loads(body)
        except Exception:  # noqa: BLE001 - best-effort sniffing
            pass

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(user_agent=config.USER_AGENT)
        page.on("response", on_response)
        for route in ("/",):
            try:
                page.goto(config.BASE_URL + route, wait_until="networkidle",
                          timeout=config.TIMEOUT * 1000)
            except Exception:  # noqa: BLE001 - keep whatever already loaded
                pass
            try:
                page.wait_for_timeout(5000)
                page.mouse.wheel(0, 4000)  # trigger lazy loading
                page.wait_for_timeout(2000)
            except Exception:  # noqa: BLE001
                pass
        # Try clicking into the first category to trigger the books endpoint.
        try:
            page.goto(config.BASE_URL + "/", wait_until="networkidle",
                      timeout=config.TIMEOUT * 1000)
        except Exception:  # noqa: BLE001
            pass
        try:
            page.wait_for_timeout(3000)
            links = page.locator("a")
            for i in range(min(links.count(), 60)):
                href = links.nth(i).get_attribute("href") or ""
                if re.search(r"categor|section|books", href):
                    try:
                        page.goto(urljoin(config.BASE_URL, href),
                                  wait_until="networkidle",
                                  timeout=config.TIMEOUT * 1000)
                    except Exception:  # noqa: BLE001
                        pass
                    page.wait_for_timeout(4000)
                    break
        except Exception:  # noqa: BLE001
            pass
        browser.close()

    _dump_debug(seen, all_requests)

    cats = next((u for u, d in seen.items() if _looks_like_categories(d)), None)
    books = next(
        (u for u, d in seen.items()
         if u != cats and _looks_like_books(d) and re.search(r"\d", u)),
        None,
    )
    if not cats:
        return None

    base = f"{urlparse(cats).scheme}://{urlparse(cats).netloc}"
    books_tpl = _generalise_books_url(books) if books else None
    if books_tpl is None:
        sess = _session()
        data = _json_of(_get(sess, cats))
        items = _extract_list(data) or [{}]
        first_id = _first_id(items)
        if first_id is not None:
            books_tpl = _resolve_books_endpoint(sess, base, set(), first_id)
    if books_tpl is None:
        return None

    book_url = next(
        (u for u, d in seen.items()
         if re.search(r"book[s]?/\d+|read-book", u) and isinstance(d, dict)),
        None,
    )
    book_tpl = re.sub(r"\d+", "{id}", book_url, count=1) if book_url else None

    return ApiMap(
        api_base=base,
        categories_url=cats,
        category_books_url=books_tpl,
        book_url=book_tpl or f"{base}/api/books/{{id}}",
        discovered_via="playwright",
        extra_urls=sorted(seen),
    )


def _dump_debug(seen: dict[str, Any], all_requests: list[str]) -> None:
    """Write everything the sniffer observed to discovery_debug.json."""
    def sample(v: Any) -> Any:
        try:
            s = str(v)
            return v if len(s) <= 1500 else s[:1500] + " ...TRUNCATED"
        except Exception:  # noqa: BLE001
            return "<unserialisable>"

    atomic_write_json(
        config.PROJECT_ROOT / "discovery_debug.json",
        {
            "requests": all_requests[-300:],
            "json_responses": {u: sample(d) for u, d in seen.items()},
        },
    )


def _generalise_books_url(url: str) -> str:
    """Turn an observed books URL into an {id}/{page} template."""
    tpl = re.sub(r"(categor(?:y|ies)|sections?)/(\d+)", r"\1/{id}", url, flags=re.I)
    tpl = re.sub(r"(categor[a-z_.]*\]?|section[a-z_.]*\]?)=(\d+)", r"\1={id}", tpl)
    if "page=" in tpl:
        tpl = re.sub(r"page=\d+", "page={page}", tpl)
    else:
        tpl += ("&" if "?" in tpl else "?") + "page={page}"
    return tpl


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def discover_api(force: bool = False) -> ApiMap:
    """Return the backend ApiMap, discovering and caching it if needed.

    Raises ``RuntimeError`` with actionable instructions if every strategy
    fails (e.g. the site is offline or protected by an anti-bot wall).
    """
    config.require(config.BASE_URL, "api_site.base_url")
    if not force:
        cached = load_json(config.API_MAP_FILE)
        if cached:
            try:
                return ApiMap.from_json(cached)
            except KeyError:
                pass  # stale/invalid cache -> rediscover

    sess = _session()
    bases, paths = _scan_bundles(sess)
    api_map = _probe(sess, bases, paths)
    if api_map is None:
        api_map = _sniff_with_playwright()
    if api_map is None:
        raise RuntimeError(
            "Could not discover the source API automatically.\n"
            "Tried: static JS bundle scan, endpoint probing"
            + (", Playwright sniffing" if _playwright_available() else
               " (Playwright not installed — install it for browser-based "
               "discovery: pip install playwright && playwright install chromium")
            + ".\nIf you know the API base URL, set api_site.api_base_url in sources.json."
        )
    atomic_write_json(config.API_MAP_FILE, api_map.to_json())
    return api_map


def _playwright_available() -> bool:
    try:
        import playwright  # noqa: F401
        return True
    except ImportError:
        return False


if __name__ == "__main__":
    # Manual test: python discovery.py [--force]
    import sys
    m = discover_api(force="--force" in sys.argv)
    print(f"via:        {m.discovered_via}")
    print(f"base:       {m.api_base}")
    print(f"categories: {m.categories_url}")
    print(f"books:      {m.category_books_url}")
    print(f"book:       {m.book_url}")
