"""Parsing of API payloads (and HTML fallbacks) into typed objects.

The backend's exact JSON key names are not guaranteed, so every accessor
tries a list of conventional key names and falls back gracefully. The raw
payload is always kept on the object so no metadata is ever lost.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

import config

# Key-name candidates, in priority order. The verified backend uses
# bookid/bookname/categoryid/categoryname.
_ID_KEYS = ("bookid", "categoryid", "id", "_id", "book_id", "category_id")
_NAME_KEYS = ("bookname", "categoryname", "name", "title", "name_ar",
              "title_ar", "book_name", "label")
_COUNT_KEYS = ("books_count", "book_count", "count", "total", "books_total")
_AUTHOR_KEYS = ("author", "author_name", "mualif", "writer")
_DEATH_KEYS = ("death_year", "death", "wafat", "author_death", "date_of_death")
_SOURCE_KEYS = ("source", "masdar", "origin")


def _pick(d: dict[str, Any], keys: Iterable[str]) -> Any:
    """Return the first present, non-empty value among *keys* in *d*."""
    for k in keys:
        v = d.get(k)
        if v not in (None, ""):
            return v
    return None


def unwrap_list(data: Any) -> list[dict[str, Any]]:
    """Unwrap common JSON envelopes to the inner list of dicts."""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("data", "categories", "sections", "books", "items", "results"):
            inner = data.get(key)
            if isinstance(inner, list):
                return [x for x in inner if isinstance(x, dict)]
            if isinstance(inner, dict) and isinstance(inner.get("data"), list):
                return [x for x in inner["data"] if isinstance(x, dict)]
    return []


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


@dataclass
class Category:
    """One library section, e.g. 'فقه عام' with 1508 books."""

    id: Any
    name: str
    books_count: int | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class Book:
    """One book inside a category."""

    id: Any
    title: str
    category: Category
    raw: dict[str, Any] = field(default_factory=dict)
    detail: dict[str, Any] = field(default_factory=dict)  # filled from book endpoint
    folder_name: str | None = None  # set when another book has the same title

    @property
    def merged(self) -> dict[str, Any]:
        """List-payload fields overlaid with (richer) detail fields."""
        merged = dict(self.raw)
        merged.update(self.detail or {})
        return merged


# ---------------------------------------------------------------------------
# Payload -> models
# ---------------------------------------------------------------------------


def parse_categories(data: Any) -> list[Category]:
    """Parse the categories endpoint payload."""
    cats: list[Category] = []
    for item in unwrap_list(data):
        cid = _pick(item, _ID_KEYS)
        name = _pick(item, _NAME_KEYS)
        if cid is None or not name:
            continue
        count = _pick(item, _COUNT_KEYS)
        cats.append(Category(
            id=cid,
            name=str(name).strip(),
            books_count=int(count) if isinstance(count, (int, float, str))
            and str(count).isdigit() else None,
            raw=item,
        ))
    return cats


def parse_books_page(data: Any, category: Category) -> list[Book]:
    """Parse one page of a category's book list."""
    books: list[Book] = []
    for item in unwrap_list(data):
        bid = _pick(item, _ID_KEYS)
        title = _pick(item, _NAME_KEYS)
        if bid is None or not title:
            continue
        books.append(Book(id=bid, title=str(title).strip(), category=category, raw=item))
    return books


def parse_pagination(data: Any, page_items: int) -> tuple[int | None, bool]:
    """Return (last_page, has_next) from a paginated payload.

    Handles Laravel-style meta blocks and falls back to 'page was non-empty'.
    """
    containers: list[dict[str, Any]] = []
    if isinstance(data, dict):
        containers.append(data)
        for key in ("meta", "pagination", "books", "data"):
            inner = data.get(key)
            if isinstance(inner, dict):
                containers.append(inner)
    for c in containers:
        last = c.get("last_page") or c.get("total_pages") or c.get("pages")
        if isinstance(last, int) and last > 0:
            return last, True
        nxt = c.get("next_page_url", c.get("next"))
        if nxt is not None:
            return None, bool(nxt)
    # Unknown scheme: keep paging while pages come back non-empty.
    return None, page_items > 0


# ---------------------------------------------------------------------------
# Metadata text file
# ---------------------------------------------------------------------------

# Fields rendered first, with the site's own Arabic labels, matching the
# metadata block shown on every book page.
_PRIMARY_FIELDS: list[tuple[str, tuple[str, ...]]] = [
    ("الكتاب", _NAME_KEYS),
    ("سنة الوفاة", _DEATH_KEYS),
    ("المؤلف", _AUTHOR_KEYS),
    ("المصدر", _SOURCE_KEYS),
]

# Raw keys that are technical plumbing, not book metadata.
_EXCLUDE_KEYS = {
    "id", "_id", "created_at", "updated_at", "deleted_at", "pivot",
    "slug", "views", "downloads_count", "image", "cover", "icon",
    # Backend-specific technical fields (rendered separately or hidden):
    "bookid", "fileurl", "booklink", "isdownloadable", "success",
    "bookdsecription", "counterview", "counterdownload",
}


def _clean_value(value: Any) -> str:
    if isinstance(value, str):
        # If the API stores HTML, reduce it to visible text.
        if "<" in value and ">" in value:
            return BeautifulSoup(value, "lxml").get_text("\n", strip=True)
        return value.strip()
    return str(value)


def _join_names(value: Any, key: str) -> str | None:
    """Join a relation list (e.g. author/publisher) by *key*."""
    if isinstance(value, list):
        names = [str(v.get(key, "")).strip() for v in value
                 if isinstance(v, dict) and v.get(key)]
        return "، ".join(n for n in names if n) or None
    if isinstance(value, str):
        return value.strip() or None
    return None


def build_metadata_text(book: Book) -> str:
    """Render every metadata field of *book* as the UTF-8 text file content.

    Layout follows the metadata block shown on the website, built from the
    verified /api/guest/book/{id} schema (bookname, bookdsecription,
    author[], publisher[], lang, categories[], metainfo[], counters), with
    tolerant fallbacks and a trailing dump of any remaining fields so
    nothing delivered by the site is ever lost.
    """
    data = book.merged
    lines: list[str] = []

    # --- Header block in the site's own format --------------------------
    lines.append(f"الكتاب : {book.title}")
    lines.append("")

    author = _join_names(data.get("author"), "authorname") or _pick(data, _AUTHOR_KEYS)
    lines.append("المؤلف :")
    if author:
        lines.append(_clean_value(author))
    lines.append("")

    death = _pick(data, _DEATH_KEYS)
    lines.append("سنة الوفاة :")
    if death:
        lines.append(_clean_value(death))
    lines.append("")

    lines.append("المصدر :")
    lines.append(urlsplit(config.BASE_URL).netloc)
    lines.append("")
    lines.append("المصدر:")
    lines.append(config.SOURCE_NAME)
    lines.append("")

    # --- Full description card (بطاقة الكتاب) as shown on the book page --
    desc = data.get("bookdsecription") or data.get("description")
    if desc:
        lines.append("بطاقة الكتاب :")
        lines.append(_clean_value(desc))
        lines.append("")

    publisher = _join_names(data.get("publisher"), "publishername")
    if publisher:
        lines.append(f"الناشر : {publisher}")
    lang = data.get("lang")
    if isinstance(lang, dict) and lang.get("langname"):
        lines.append(f"اللغة : {lang['langname']}")
    cats = data.get("categories")
    cat_names = _join_names(cats, "categoryname") or book.category.name
    lines.append(f"القسم : {cat_names}")
    if data.get("counterview") is not None:
        lines.append(f"عدد المشاهدات : {data['counterview']}")
    if data.get("counterdownload") is not None:
        lines.append(f"عدد التحميلات : {data['counterdownload']}")
    lines.append("")

    # --- Embedded EPUB metadata (metainfo) -------------------------------
    metainfo = data.get("metainfo")
    if isinstance(metainfo, list) and metainfo:
        lines.append("---- معلومات الملف ----")
        for m in metainfo:
            if isinstance(m, dict) and m.get("meta_name"):
                lines.append(f"{m['meta_name']}: {_clean_value(m.get('meta_value', ''))}")
        lines.append("")

    # --- Anything else the API delivered, so nothing is lost -------------
    used = set(_NAME_KEYS) | set(_AUTHOR_KEYS) | set(_DEATH_KEYS) | _EXCLUDE_KEYS \
        | {"author", "publisher", "lang", "categories", "metainfo", "publisheryear"}
    extra = {
        k: v for k, v in data.items()
        if k not in used and v not in (None, "", [], {})
        and not isinstance(v, (dict, list))
    }
    if extra:
        lines.append("---- بيانات إضافية ----")
        for k, v in extra.items():
            lines.append(f"{k}: {_clean_value(v)}")
        lines.append("")

    return "\n".join(lines).strip() + "\n"


# ---------------------------------------------------------------------------
# HTML fallback (used only if the API ever serves HTML pages)
# ---------------------------------------------------------------------------


def parse_categories_html(html: str) -> list[dict[str, str]]:
    """Extract category links from a server-rendered page (fallback path)."""
    soup = BeautifulSoup(html, "lxml")
    out: list[dict[str, str]] = []
    for a in soup.select("a[href]"):
        href = a.get("href", "")
        text = a.get_text(strip=True)
        if text and any(t in href for t in ("categor", "section")):
            out.append({"name": text, "href": href})
    return out
