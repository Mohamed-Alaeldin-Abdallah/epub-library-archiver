"""Book download pipeline: folder layout, EPUB fetch, verification, skipping.

Folder layout produced::

    <library>/
        <category>/
            <book>/
                <book>.epub
                معلومات الكتاب - <book>.txt
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from urllib.parse import quote, urljoin

import config
from crawler import Crawler, HttpClient
from logger import log_error, log_ok, log_skipped
from parser import Book, build_metadata_text
from state import StateManager
from utils import ensure_dir, find_epub_url, sanitize_filename


class Outcome(Enum):
    """Result of processing one book."""

    DOWNLOADED = "downloaded"
    SKIPPED = "skipped"
    FAILED = "failed"


@dataclass
class BookResult:
    book: Book
    outcome: Outcome
    message: str = ""


def book_paths(book: Book) -> tuple[Path, Path, Path]:
    """Return (book_folder, epub_path, metadata_path) for *book*."""
    cat_dir = config.DOWNLOAD_FOLDER / sanitize_filename(book.category.name)
    title = book.folder_name or sanitize_filename(book.title)
    folder = cat_dir / title
    epub = folder / f"{title}.epub"
    meta = folder / f"{config.METADATA_PREFIX}{title}.txt"
    return folder, epub, meta


def is_complete(book: Book) -> bool:
    """Duplicate detection: folder AND epub AND metadata txt all exist."""
    folder, epub, meta = book_paths(book)
    return (
        folder.is_dir()
        and epub.is_file() and epub.stat().st_size >= config.MIN_EPUB_SIZE
        and meta.is_file() and meta.stat().st_size > 0
    )


def _verify_epub(path: Path) -> str | None:
    """Return None if *path* is a plausible EPUB, else a failure reason."""
    if not path.is_file():
        return "file missing after download"
    size = path.stat().st_size
    if size < config.MIN_EPUB_SIZE:
        return f"file too small ({size} bytes)"
    with open(path, "rb") as fh:
        magic = fh.read(2)
    if magic != config.EPUB_MAGIC:
        return "not a ZIP/EPUB container (bad magic bytes)"
    return None


class FolderClaims:
    """Gives every book its own folder, even when titles are identical.

    Titles are not unique inside a category. The first book keeps the plain
    title; any other book id gets "<title> [<id>]".
    """

    def __init__(self, state: StateManager) -> None:
        self._owner: dict[tuple[str, str], str] = {}
        # Real downloads outrank "existing" records, and the newest of them
        # is the one whose files are on disk.
        records = sorted(
            state.entries().items(),
            key=lambda kv: (str(kv[1].get("url", "")).startswith("http"),
                            kv[1].get("timestamp", "")),
            reverse=True)
        for book_id, entry in records:
            self._owner.setdefault(
                self._key(entry["category"], entry["book"]), book_id)

    @staticmethod
    def _key(category: str, title: str) -> tuple[str, str]:
        # casefold: Windows folder names are case-insensitive.
        return (sanitize_filename(category).casefold(),
                sanitize_filename(title).casefold())

    def claim(self, book: Book) -> None:
        """Set ``book.folder_name`` if the plain title is already taken."""
        owner = self._owner.setdefault(
            self._key(book.category.name, book.title), str(book.id))
        if owner != str(book.id):
            suffix = f" [{book.id}]"
            book.folder_name = (
                sanitize_filename(book.title, 150 - len(suffix)) + suffix)


class Downloader:
    """Downloads a single book: metadata txt + verified EPUB."""

    def __init__(self, client: HttpClient, crawler: Crawler,
                 state: StateManager, api_base: str) -> None:
        self._client = client
        self._crawler = crawler
        self._state = state
        self._api_base = api_base
        self.claims = FolderClaims(state)

    async def process(self, book: Book) -> BookResult:
        """Download *book* if needed; skip when already complete."""
        cat = book.category.name
        try:
            if self._state.is_downloaded(str(book.id)) and is_complete(book):
                log_skipped(cat, book.title)
                return BookResult(book, Outcome.SKIPPED)
            if is_complete(book):
                # Files exist from a previous run that predates the state file.
                self._state.mark_downloaded(str(book.id), cat, book.title, "existing")
                log_skipped(cat, book.title, "Existing files verified")
                return BookResult(book, Outcome.SKIPPED)

            # 1. Full metadata (also usually carries the EPUB link).
            await self._crawler.fetch_book_detail(book)

            # 2. Locate the EPUB URL.
            if book.merged.get("isdownloadable") is False:
                log_error(cat, book.title, "Book is marked not downloadable on the site")
                return BookResult(book, Outcome.FAILED, "not downloadable")
            epub_url = self._resolve_epub_url(book)
            if not epub_url:
                log_error(cat, book.title, "No EPUB link found in metadata")
                return BookResult(book, Outcome.FAILED, "missing EPUB link")

            # 3. Write both files (epub goes to a .part file first).
            folder, epub_path, meta_path = book_paths(book)
            ensure_dir(folder)
            meta_path.write_text(build_metadata_text(book), encoding="utf-8")

            part = epub_path.with_suffix(".epub.part")
            try:
                with open(part, "wb") as sink:
                    await self._client.get_bytes_to(epub_url, sink)
                part.replace(epub_path)
                reason = _verify_epub(epub_path)
                if reason:
                    epub_path.unlink(missing_ok=True)
                    log_error(cat, book.title, f"Corrupted download: {reason}")
                    return BookResult(book, Outcome.FAILED, reason)
            finally:
                part.unlink(missing_ok=True)

            # 4. Record success.
            self._state.mark_downloaded(str(book.id), cat, book.title, epub_url)
            log_ok(cat, book.title)
            return BookResult(book, Outcome.DOWNLOADED)

        except Exception as exc:  # noqa: BLE001 - one bad book must not kill the run
            log_error(cat, getattr(book, "title", "?"),
                      f"{type(exc).__name__}: {exc}")
            return BookResult(book, Outcome.FAILED, str(exc))

    def _resolve_epub_url(self, book: Book) -> str | None:
        """Find the EPUB URL in the book payloads, else try known routes."""
        url = find_epub_url(book.merged)
        if url:
            if not url.startswith("http"):
                # Relative storage path -> absolute against API host.
                url = urljoin(self._api_base + "/", url.lstrip("/"))
            # Encode Arabic path segments safely.
            return quote(url, safe=":/?&=%")
        # Conventional fallback download routes.
        for tpl in ("api/books/{id}/download", "api/book/{id}/download",
                    "api/download-book/{id}", "download-book/{id}"):
            candidate = f"{self._api_base}/{tpl.format(id=book.id)}"
            return candidate  # first candidate; failure is logged by caller
        return None
