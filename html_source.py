"""Downloader for a server-rendered HTML library (html_site in sources.json).

Run:  python html_source.py            (options: --workers N, --category TEXT)

Shares the same output root as the API downloader (main.py):
existing category folders are reused, new ones are created, and a book that
already exists (from either site) is never downloaded twice.

Per book, the site offers up to two files:

* a direct EPUB  at /epubs/NNN/<id>.epub  (preferred — used when present)
* a RAR archive  at /books/NNN/<id>.rar   (contains .bok or, rarely, .epub)

Rules implemented:
1. If a direct EPUB exists -> download it.
2. Else download the RAR and look inside: keep an .epub if found.
3. If the book is BOK-only -> keep nothing: any partial folder for it is
   removed and the book is logged in skipped.log as removed.

The site is server-rendered PHP, so plain HTML parsing works — no API
discovery or browser is needed.
"""
from __future__ import annotations

import argparse
import asyncio
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import urljoin

from bs4 import BeautifulSoup

import config
from crawler import HttpClient
from logger import log_error, log_ok, log_skipped
from progress import ProgressDisplay
from robots import RobotsError
from state import StateManager
from utils import ensure_dir, sanitize_filename

# ---------------------------------------------------------------------------
# Site constants
# ---------------------------------------------------------------------------
SITE_BASE = config.HTML_BASE_URL
CATEGORIES_URL = f"{SITE_BASE}/index.php/categories"
STATE_FILE = config.HTML_STATE_FILE

_BOOK_LINK_RE = re.compile(r"/index\.php/book/(\d+)")
_CATEGORY_LINK_RE = re.compile(r"/index\.php/category/(\d+)")
_LAST_PAGE_RE = re.compile(r"الصفحة\s*\d+\s*من\s*(\d+)")
_TOTAL_RE = re.compile(r"العدد الكلي\s*:\s*(\d+)")
_EPUB_HREF_RE = re.compile(r'href=["\']([^"\']*/epubs/[^"\']+\.epub)["\']', re.I)
_RAR_HREF_RE = re.compile(r'href=["\']([^"\']*/books/[^"\']+\.rar)["\']', re.I)

# Candidate extractors for .rar archives, tried in order (Windows-friendly).
_SEVENZIP_CANDIDATES = [
    r"C:\Program Files\7-Zip\7z.exe",
    r"C:\Program Files (x86)\7-Zip\7z.exe",
    "7z", "unrar",
]


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


@dataclass
class HtmlCategory:
    id: int
    name: str
    books_count: int | None = None


@dataclass
class HtmlBook:
    id: int
    title: str
    category: HtmlCategory
    author: str = ""
    meta_text: str = ""
    epub_url: str | None = None
    rar_url: str | None = None

    @property
    def state_key(self) -> str:
        return f"old:{self.id}"


# ---------------------------------------------------------------------------
# HTML parsing
# ---------------------------------------------------------------------------


def parse_categories_page(html: str) -> list[HtmlCategory]:
    """Extract every category (id, name, count) from the categories page."""
    soup = BeautifulSoup(html, "lxml")
    cats: dict[int, HtmlCategory] = {}
    for a in soup.find_all("a", href=True):
        m = _CATEGORY_LINK_RE.search(a["href"])
        if not m:
            continue
        cid = int(m.group(1))
        name = a.get_text(strip=True)
        if not name or name in ("قائمة الأقسام",):
            continue
        # A count like "(عدد الكتب: 575)" usually sits near the link.
        count = None
        context = a.parent.get_text(" ", strip=True) if a.parent else ""
        cm = re.search(r"عدد الكتب\s*:\s*(\d+)", context) or re.search(
            rf"{re.escape(name)}\s*\((\d+)\)", context)
        if cm:
            count = int(cm.group(1))
        if cid not in cats or (count and not cats[cid].books_count):
            cats[cid] = HtmlCategory(id=cid, name=name, books_count=count)
    return sorted(cats.values(), key=lambda c: c.id)


def parse_category_page(html: str, category: HtmlCategory
                        ) -> tuple[list[tuple[int, str]], int | None]:
    """Return ([(book_id, title), ...], last_page) for one listing page."""
    soup = BeautifulSoup(html, "lxml")
    books: list[tuple[int, str]] = []
    seen: set[int] = set()
    for a in soup.find_all("a", href=True):
        m = _BOOK_LINK_RE.search(a["href"])
        if not m:
            continue
        bid = int(m.group(1))
        title = (a.get("title") or a.get_text(strip=True) or "").strip()
        if bid not in seen and title:
            seen.add(bid)
            books.append((bid, title))
    text = soup.get_text(" ", strip=True)
    lp = _LAST_PAGE_RE.search(text)
    last_page = int(lp.group(1)) if lp else None
    if category.books_count is None:
        tm = _TOTAL_RE.search(text)
        if tm:
            category.books_count = int(tm.group(1))
    return books, last_page


def parse_book_page(html: str, book: HtmlBook) -> None:
    """Fill *book* with author, metadata text, and download links."""
    soup = BeautifulSoup(html, "lxml")

    # Title from <title> ("BookName • site name") is the most reliable.
    if soup.title and soup.title.get_text(strip=True):
        t = soup.title.get_text(strip=True).split("•")[0].strip()
        if t:
            book.title = t

    # Author: the anchor pointing at /author/ near "ترجمة المؤلف".
    for a in soup.find_all("a", href=True):
        if "/index.php/author/" in a["href"]:
            name = a.get_text(strip=True)
            if name:
                book.author = name
                break

    # Metadata card: the smallest element whose text contains "الكتاب:".
    best: str | None = None
    for el in soup.find_all(["div", "p", "td", "section"]):
        text = el.get_text("\n", strip=True)
        if "الكتاب:" in text and len(text) < 4000:
            if best is None or len(text) < len(best):
                best = text
    book.meta_text = best or ""

    # Download links (absolute or relative).
    em = _EPUB_HREF_RE.search(html)
    rm = _RAR_HREF_RE.search(html)
    book.epub_url = urljoin(SITE_BASE + "/", em.group(1)) if em else None
    book.rar_url = urljoin(SITE_BASE + "/", rm.group(1)) if rm else None


def build_metadata_text(book: HtmlBook) -> str:
    """Compose the معلومات الكتاب text file content."""
    lines: list[str] = []
    if book.author:
        lines += [f"ترجمة المؤلف: {book.author}", ""]
    if book.meta_text:
        lines += [book.meta_text, ""]
    else:
        lines += [f"الكتاب: {book.title}", ""]
    lines += [
        f"القسم: {book.category.name}",
        f"المصدر: {SITE_BASE}/index.php/book/{book.id}",
        f"المصدر: {config.HTML_SOURCE_NAME}",
    ]
    return "\n".join(lines).strip() + "\n"


# ---------------------------------------------------------------------------
# RAR handling
# ---------------------------------------------------------------------------


def extract_epub_from_archive(archive: Path, workdir: Path) -> Path | None:
    """Extract *archive* and return the path of the first .epub inside.

    Tries zipfile (some archives are actually zip), then the `rarfile`
    library, then 7-Zip/unrar executables. Returns None if the archive
    contains no epub. Raises RuntimeError if extraction is impossible.
    """
    out = ensure_dir(workdir / "extracted")

    # 1. Maybe it is really a ZIP.
    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(out)
        return _find_epub(out)

    # 2. rarfile library (needs an unrar backend, but finds one itself).
    try:
        import rarfile  # type: ignore
        try:
            with rarfile.RarFile(str(archive)) as rf:
                rf.extractall(str(out))
            return _find_epub(out)
        except rarfile.Error:
            pass  # fall through to external tools
    except ImportError:
        pass

    # 3. External extractors.
    for exe in _SEVENZIP_CANDIDATES:
        try:
            cmd = ([exe, "x", "-y", f"-o{out}", str(archive)]
                   if "7z" in Path(exe).name.lower()
                   else [exe, "x", "-y", str(archive), str(out) + "\\"])
            res = subprocess.run(cmd, capture_output=True, timeout=300)
            if res.returncode == 0:
                return _find_epub(out)
        except (OSError, subprocess.TimeoutExpired):
            continue

    raise RuntimeError(
        "Cannot extract .rar — install 7-Zip (https://www.7-zip.org) or "
        "`pip install rarfile` with WinRAR/UnRAR available."
    )


def _find_epub(root: Path) -> Path | None:
    for p in sorted(root.rglob("*.epub")):
        if p.stat().st_size >= config.MIN_EPUB_SIZE:
            return p
    return None


# ---------------------------------------------------------------------------
# Filesystem layout (same scheme as the API downloader)
# ---------------------------------------------------------------------------


def book_paths(book: HtmlBook) -> tuple[Path, Path, Path]:
    cat_dir = config.DOWNLOAD_FOLDER / sanitize_filename(book.category.name)
    title = sanitize_filename(book.title)
    folder = cat_dir / title
    return (folder, folder / f"{title}.epub",
            folder / f"{config.METADATA_PREFIX}{title}.txt")


def is_complete(book: HtmlBook) -> bool:
    folder, epub, meta = book_paths(book)
    return (folder.is_dir()
            and epub.is_file() and epub.stat().st_size >= config.MIN_EPUB_SIZE
            and meta.is_file() and meta.stat().st_size > 0)


def _verify_epub(path: Path) -> str | None:
    if not path.is_file():
        return "file missing"
    if path.stat().st_size < config.MIN_EPUB_SIZE:
        return f"too small ({path.stat().st_size} bytes)"
    with open(path, "rb") as fh:
        if fh.read(2) != config.EPUB_MAGIC:
            return "not a ZIP/EPUB container"
    return None


def remove_book_data(book: HtmlBook) -> None:
    """Delete every trace of *book* (folder + epub + info)."""
    folder, _, _ = book_paths(book)
    if folder.is_dir():
        shutil.rmtree(folder, ignore_errors=True)


# ---------------------------------------------------------------------------
# Crawling
# ---------------------------------------------------------------------------


class HtmlSourceCrawler:
    """Walks categories -> listing pages -> book pages."""

    def __init__(self, client: HttpClient) -> None:
        self._client = client

    async def _get_html(self, url: str) -> str | None:
        return await self._client._request(url, want="text")  # shared retry logic

    async def fetch_categories(self) -> list[HtmlCategory]:
        html = await self._get_html(CATEGORIES_URL)
        if not html:
            raise RuntimeError(f"Cannot load {CATEGORIES_URL}")
        cats = parse_categories_page(html)
        if not cats:
            raise RuntimeError("No categories found on the categories page")
        return cats

    async def iter_books(self, cat: HtmlCategory) -> AsyncIterator[list[tuple[int, str]]]:
        page, last_page = 1, None
        seen: set[int] = set()
        while True:
            url = (f"{SITE_BASE}/index.php/category/{cat.id}" if page == 1
                   else f"{SITE_BASE}/index.php/category/{cat.id}/page-{page}")
            html = await self._get_html(url)
            if not html:
                break
            books, lp = parse_category_page(html, cat)
            last_page = last_page or lp
            fresh = [(b, t) for b, t in books if b not in seen]
            seen.update(b for b, _ in fresh)
            if fresh:
                yield fresh
            if last_page is not None and page >= last_page:
                break
            if not fresh:
                break
            page += 1

    async def fetch_book(self, book: HtmlBook) -> bool:
        html = await self._get_html(f"{SITE_BASE}/index.php/book/{book.id}")
        if not html:
            return False
        parse_book_page(html, book)
        return True


# ---------------------------------------------------------------------------
# Download pipeline
# ---------------------------------------------------------------------------


class HtmlSourceDownloader:
    def __init__(self, client: HttpClient, crawler: HtmlSourceCrawler,
                 state: StateManager) -> None:
        self._client = client
        self._crawler = crawler
        self._state = state

    async def process(self, book: HtmlBook) -> str:
        """Return one of: 'downloaded', 'skipped', 'failed'."""
        cat = book.category.name
        try:
            if is_complete(book):
                if not self._state.is_downloaded(book.state_key):
                    self._state.mark_downloaded(book.state_key, cat, book.title,
                                                "existing")
                log_skipped(cat, book.title)
                return "skipped"
            if self._state.is_downloaded(book.state_key):
                # Recorded before (possibly as BOK-only removal) -> skip.
                log_skipped(cat, book.title, "Recorded in previous run")
                return "skipped"

            if not await self._crawler.fetch_book(book):
                log_error(cat, book.title, "Book page failed to load")
                return "failed"

            # Fast path: direct EPUB.
            if book.epub_url:
                ok = await self._download_epub(book, book.epub_url)
                if ok:
                    return "downloaded"
                # direct epub failed -> fall back to RAR inspection

            # RAR path.
            if book.rar_url:
                return await self._process_rar(book)

            # Neither link -> nothing to keep.
            remove_book_data(book)
            self._state.mark_downloaded(book.state_key, cat, book.title,
                                        "no-files")
            log_skipped(cat, book.title, "No downloadable files — removed")
            return "skipped"

        except Exception as exc:  # noqa: BLE001 - never kill the whole run
            log_error(cat, book.title, f"{type(exc).__name__}: {exc}")
            return "failed"

    async def _download_epub(self, book: HtmlBook, url: str) -> bool:
        folder, epub_path, meta_path = book_paths(book)
        ensure_dir(folder)
        part = epub_path.with_suffix(".epub.part")
        try:
            with open(part, "wb") as sink:
                await self._client.get_bytes_to(url, sink)
            part.replace(epub_path)
        except Exception as exc:  # noqa: BLE001
            part.unlink(missing_ok=True)
            log_error(book.category.name, book.title,
                      f"EPUB download failed: {type(exc).__name__}: {exc}")
            return False
        reason = _verify_epub(epub_path)
        if reason:
            epub_path.unlink(missing_ok=True)
            log_error(book.category.name, book.title, f"Corrupted EPUB: {reason}")
            return False
        meta_path.write_text(build_metadata_text(book), encoding="utf-8")
        self._state.mark_downloaded(book.state_key, book.category.name,
                                    book.title, url)
        log_ok(book.category.name, book.title)
        return True

    async def _process_rar(self, book: HtmlBook) -> str:
        """Download the RAR, keep an epub inside if any, else remove all."""
        cat = book.category.name
        with tempfile.TemporaryDirectory(prefix="html_source_") as td:
            tmp = Path(td)
            rar_path = tmp / f"{book.id}.rar"
            try:
                with open(rar_path, "wb") as sink:
                    await self._client.get_bytes_to(book.rar_url, sink)
            except Exception as exc:  # noqa: BLE001
                log_error(cat, book.title,
                          f"RAR download failed: {type(exc).__name__}: {exc}")
                return "failed"
            try:
                epub_inside = await asyncio.to_thread(
                    extract_epub_from_archive, rar_path, tmp)
            except RuntimeError as exc:
                log_error(cat, book.title, str(exc))
                return "failed"

            if epub_inside is None:
                # BOK-only book: clean every trace, remember the decision.
                remove_book_data(book)
                self._state.mark_downloaded(book.state_key, cat, book.title,
                                            "bok-only-removed")
                log_skipped(cat, book.title, "BOK-only archive — removed")
                return "skipped"

            folder, epub_path, meta_path = book_paths(book)
            ensure_dir(folder)
            shutil.move(str(epub_inside), epub_path)
            reason = _verify_epub(epub_path)
            if reason:
                epub_path.unlink(missing_ok=True)
                log_error(cat, book.title, f"Corrupted EPUB in RAR: {reason}")
                return "failed"
            meta_path.write_text(build_metadata_text(book), encoding="utf-8")
            self._state.mark_downloaded(book.state_key, cat, book.title,
                                        book.rar_url or "")
            log_ok(cat, book.title, "Downloaded successfully (from RAR)")
            return "downloaded"


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


async def run(args: argparse.Namespace) -> int:
    config.require(config.HTML_BASE_URL, "html_site.base_url")
    if args.workers:
        config.MAX_WORKERS = args.workers
    ensure_dir(config.DOWNLOAD_FOLDER)
    state = StateManager(STATE_FILE)

    session = HttpClient.make_session()
    failed = 0
    categories_seen = 0
    try:
        client = HttpClient(session)
        crawler = HtmlSourceCrawler(client)
        downloader = HtmlSourceDownloader(client, crawler, state)

        categories = await crawler.fetch_categories()
        if args.category:
            categories = [c for c in categories if args.category in c.name]
        categories_seen = len(categories)
        total = sum(c.books_count or 0 for c in categories)
        print(f"Found {categories_seen} categories, ~{total or 'unknown'} books.")

        with ProgressDisplay() as display:
            display.set_total(total or 0, already_done=0)
            sem = asyncio.Semaphore(config.MAX_WORKERS)
            found = 0

            async def handle(b: HtmlBook) -> None:
                async with sem:
                    display.set_current_book(b.title)
                    outcome = await downloader.process(b)
                    display.book_finished(outcome)

            for cat in categories:
                display.start_category(cat.name, cat.books_count or 0)
                pending: list[asyncio.Task] = []
                async for page in crawler.iter_books(cat):
                    found += len(page)
                    if found > display.stats.total_books:
                        display.set_total(found, display.stats.already_done)
                    for bid, title in page:
                        book = HtmlBook(id=bid, title=title, category=cat)
                        if is_complete(book) or state.is_downloaded(book.state_key):
                            log_skipped(cat.name, title)
                            display.book_finished("skipped")
                            continue
                        pending.append(asyncio.create_task(handle(book)))
                if pending:
                    await asyncio.gather(*pending)

            display.print_summary(categories_seen)
            failed = display.stats.failed
    finally:
        await session.close()
        state.flush()
    return 0 if not failed else 2


def main() -> None:
    ap = argparse.ArgumentParser(description="Download EPUBs from the configured HTML source")
    ap.add_argument("--workers", type=int, default=None)
    ap.add_argument("--category", default=None,
                    help="only categories whose name contains this text")
    args = ap.parse_args()
    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
            sys.stderr.reconfigure(encoding="utf-8")
        except AttributeError:
            pass
    try:
        sys.exit(asyncio.run(run(args)))
    except RobotsError as exc:
        sys.exit(f"Stopped: {exc}")
    except KeyboardInterrupt:
        print("\nInterrupted — progress saved. Run `python html_source.py` "
              "again to resume.")
        sys.exit(130)


if __name__ == "__main__":
    main()
