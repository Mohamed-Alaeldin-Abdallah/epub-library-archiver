"""Utility helpers: filename sanitisation, atomic JSON IO, formatting."""
from __future__ import annotations

import json
import os
import re
import tempfile
import unicodedata
from pathlib import Path
from typing import Any

# Characters Windows forbids in file/folder names, plus control chars.
_WINDOWS_INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
# Names reserved by Windows regardless of extension.
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_MAX_NAME_LEN = 150  # keep total paths well under the Windows 260-char limit


def sanitize_filename(name: str, max_len: int = _MAX_NAME_LEN) -> str:
    """Return *name* made safe for Windows/NTFS while preserving Arabic text.

    - Replaces invalid characters with a space
    - Collapses whitespace
    - Strips trailing dots/spaces (illegal on Windows)
    - Avoids reserved device names
    - Truncates to *max_len* characters (grapheme-safe enough for filenames)
    """
    name = unicodedata.normalize("NFC", name)
    name = _WINDOWS_INVALID.sub(" ", name)
    name = re.sub(r"\s+", " ", name).strip()
    name = name.rstrip(". ")
    if not name:
        name = "untitled"
    if name.upper() in _WINDOWS_RESERVED:
        name = f"_{name}"
    if len(name) > max_len:
        name = name[:max_len].rstrip(". ")
    return name


def ensure_dir(path: Path) -> Path:
    """Create *path* (and parents) if missing; return it."""
    path.mkdir(parents=True, exist_ok=True)
    return path


def atomic_write_json(path: Path, data: Any) -> None:
    """Write JSON to *path* atomically (write temp file, then replace).

    Prevents a corrupted state file if the process is killed mid-write.
    """
    ensure_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_json(path: Path, default: Any = None) -> Any:
    """Load JSON from *path*; return *default* on missing/corrupt file."""
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return default


def format_duration(seconds: float) -> str:
    """Format seconds as e.g. '12h 34m' or '4m 07s'."""
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def looks_like_url(value: str) -> bool:
    """True if *value* looks like an absolute http(s) URL."""
    return isinstance(value, str) and value.startswith(("http://", "https://"))


def find_epub_url(obj: Any) -> str | None:
    """Recursively search a JSON structure for the most likely EPUB URL.

    Prefers values ending in ``.epub``; falls back to URLs whose key or value
    mentions epub/download/file.
    """
    candidates: list[tuple[int, str]] = []

    def walk(node: Any, key_hint: str = "") -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, str(k).lower())
        elif isinstance(node, list):
            for item in node:
                walk(item, key_hint)
        elif isinstance(node, str):
            val = node.strip()
            low = val.lower()
            if low.endswith(".epub") and looks_like_url(val):
                candidates.append((0, val))
            elif ".epub" in low and looks_like_url(val):
                candidates.append((1, val))
            elif looks_like_url(val) and any(
                t in key_hint for t in ("epub", "download", "file", "book_file", "url")
            ) and any(t in key_hint or t in low for t in ("epub", "download", "file")):
                candidates.append((2, val))
            elif low.endswith(".epub"):
                # Relative path to an epub
                candidates.append((1, val))

    walk(obj)
    if not candidates:
        return None
    candidates.sort(key=lambda c: c[0])
    return candidates[0][1]
