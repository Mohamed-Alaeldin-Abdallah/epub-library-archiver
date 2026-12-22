"""Central configuration.

Site addresses and personal paths are NOT stored in the code. They come from
``sources.json``, which is git-ignored; copy ``sources.example.json`` to start.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

PROJECT_ROOT: Path = Path(__file__).resolve().parent
SOURCES_FILE: Path = PROJECT_ROOT / "sources.json"


def _load_sources(path: Path) -> dict[str, Any]:
    """Read the local settings file; an absent file means "not configured"."""
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"{path.name} is not valid JSON: {exc}") from exc


_SOURCES = _load_sources(SOURCES_FILE)
_API_SITE: dict[str, Any] = _SOURCES.get("api_site", {})
_HTML_SITE: dict[str, Any] = _SOURCES.get("html_site", {})


def require(value: str, key: str) -> str:
    """Return *value*, or stop with a helpful message when it is not set."""
    if not value:
        raise SystemExit(
            f"'{key}' is not set. Copy sources.example.json to sources.json "
            "and fill in a source you are allowed to download from.")
    return value


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------
BASE_URL: str = _API_SITE.get("base_url", "").rstrip("/")
API_BASE_URL: str = _API_SITE.get("api_base_url", "").rstrip("/")
SOURCE_NAME: str = _API_SITE.get("source_name", "")

HTML_BASE_URL: str = _HTML_SITE.get("base_url", "").rstrip("/")
HTML_SOURCE_NAME: str = _HTML_SITE.get("source_name", "")

# Folder names that win when merge_and_report.py merges spelling variants.
PREFERRED_CATEGORIES: set[str] = set(_SOURCES.get("preferred_categories", []))

# ---------------------------------------------------------------------------
# Output layout
# ---------------------------------------------------------------------------
DOWNLOAD_FOLDER: Path = Path(
    _SOURCES.get("download_folder") or PROJECT_ROOT / "library")
LOGS_FOLDER: Path = PROJECT_ROOT / "logs"
STATE_FILE: Path = PROJECT_ROOT / "download_state.json"
HTML_STATE_FILE: Path = PROJECT_ROOT / _HTML_SITE.get(
    "state_file", "html_source_state.json")
API_MAP_FILE: Path = PROJECT_ROOT / "api_map.json"

# ---------------------------------------------------------------------------
# Politeness: the interval is global, not per worker
# ---------------------------------------------------------------------------
MAX_WORKERS: int = 5             # concurrent transfers
REQUEST_INTERVAL: float = 0.5    # min seconds between any two requests
TIMEOUT: int = 60                # seconds, per request
RETRY_COUNT: int = 5             # max retries per request/download
RETRY_BACKOFF_BASE: float = 2.0  # exponential backoff: base ** attempt seconds
RETRY_BACKOFF_MAX: float = 60.0  # cap for a single backoff sleep
RETRY_AFTER_MAX: float = 300.0   # cap for a server-requested pause

# ---------------------------------------------------------------------------
# HTTP identity: say what we are instead of posing as a browser
# ---------------------------------------------------------------------------
USER_AGENT: str = _SOURCES.get("user_agent") or (
    "epub-archiver/1.0 (personal, non-commercial)")

HEADERS: dict[str, str] = {
    "User-Agent": USER_AGENT,
    "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
    "Accept-Language": "ar,en;q=0.8",
}

# ---------------------------------------------------------------------------
# Verification / naming
# ---------------------------------------------------------------------------
MIN_EPUB_SIZE: int = 1024  # bytes; smaller files are treated as corrupt
EPUB_MAGIC: bytes = b"PK"  # EPUB files are ZIP containers
METADATA_PREFIX: str = "معلومات الكتاب - "
