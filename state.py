"""Resume state persisted to download_state.json.

Each completed book is recorded as::

    {
      "category": "فقه عام",
      "book": "الروض المربع",
      "url": "https://.../book.epub",
      "downloaded": true,
      "timestamp": "2026-07-07T12:34:56"
    }

keyed by a stable book id, so an interrupted run resumes exactly where it
stopped and never redownloads existing files.
"""
from __future__ import annotations

import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from config import STATE_FILE
from utils import atomic_write_json, load_json


class StateManager:
    """Thread/async-safe persistent record of downloaded books."""

    def __init__(self, path: Path = STATE_FILE) -> None:
        self._path = path
        self._lock = threading.Lock()
        raw = load_json(path, default={}) or {}
        self._books: dict[str, dict[str, Any]] = raw.get("books", {})
        self._dirty = 0

    # -- queries ------------------------------------------------------------

    def is_downloaded(self, book_id: str) -> bool:
        """True if *book_id* was recorded as fully downloaded."""
        entry = self._books.get(str(book_id))
        return bool(entry and entry.get("downloaded"))

    def entries(self) -> dict[str, dict[str, Any]]:
        """Return every recorded book, keyed by id."""
        return self._books

    def count_downloaded(self) -> int:
        """Number of books recorded as downloaded."""
        return sum(1 for e in self._books.values() if e.get("downloaded"))

    # -- mutation -----------------------------------------------------------

    def mark_downloaded(self, book_id: str, category: str, book: str, url: str) -> None:
        """Record a successful download and persist to disk."""
        with self._lock:
            self._books[str(book_id)] = {
                "category": category,
                "book": book,
                "url": url,
                "downloaded": True,
                "timestamp": datetime.now().isoformat(timespec="seconds"),
            }
            self._dirty += 1
            # Persist every update; the file is small relative to download time
            # and atomic writes make this crash-safe.
            self._flush_locked()

    def _flush_locked(self) -> None:
        atomic_write_json(self._path, {"books": self._books})

    def flush(self) -> None:
        """Force a save (called on shutdown)."""
        with self._lock:
            self._flush_locked()
