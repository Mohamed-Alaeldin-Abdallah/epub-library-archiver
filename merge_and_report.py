"""Merge near-matching category folders in the library, remove
duplicate books, and produce a full count report.

Run:  python merge_and_report.py            (add --dry-run to preview only)

What it does, in order:

1. Scans every category folder under the library root.
2. Groups folders whose names are the same category written differently:
   * definite-article variants:      "فقه حنفي"  == "الفقه الحنفي"
   * the "مرقم آليا" variants:        "العقيدة - مرقم آليا" -> "العقيدة"
   * known aliases:                   "السيرة والشمائل" == "السيرة والشمائل عربي"
3. Merges each group into one canonical folder (preferring a
   name listed in preferred_categories when present, else the folder that
   already holds the most books). Book folders are MOVED; when the same
   book exists in both places the more complete copy is kept and the
   duplicate is deleted.
4. Prints and saves a report: number of categories, books per category,
   incomplete book folders, and the grand total.

The report alone (no changes) can be produced with --report-only.
"""
from __future__ import annotations

import argparse
import re
import shutil
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

import config


_MURAQQAM_RE = re.compile(r"\s*-?\s*مرقم\s+آليا\s*$")
_DIACRITICS_RE = re.compile(r"[ً-ٰٟـ]")  # harakat + tatweel


def normalize(name: str) -> str:
    """Reduce a category name to a comparison key.

    Removes diacritics, the trailing "مرقم آليا" marker, the definite
    article from each word, and the generic trailing word "عربي", so that
    all spelling variants of one category map to the same key.
    """
    s = unicodedata.normalize("NFC", name).strip()
    s = _DIACRITICS_RE.sub("", s)
    s = _MURAQQAM_RE.sub("", s)
    words = []
    for w in re.split(r"\s+", s):
        w = w.strip("-–—()")
        if not w:
            continue
        if w.startswith("وال") and len(w) > 4:
            w = w[3:]
        elif w.startswith("ال") and len(w) > 3:
            w = w[2:]
        words.append(w)
    if words and words[-1] == "عربي":
        words.pop()
    return " ".join(words)


# ---------------------------------------------------------------------------
# Book-folder inspection
# ---------------------------------------------------------------------------


def epub_of(book_dir: Path) -> Path | None:
    for p in book_dir.glob("*.epub"):
        if p.stat().st_size >= config.MIN_EPUB_SIZE:
            return p
    return None


def is_complete_book(book_dir: Path) -> bool:
    if epub_of(book_dir) is None:
        return False
    return any(p.stat().st_size > 0 for p in book_dir.glob("*.txt"))


def count_books(cat_dir: Path) -> tuple[int, int]:
    """Return (complete_books, incomplete_folders) inside *cat_dir*."""
    complete = incomplete = 0
    for d in cat_dir.iterdir():
        if not d.is_dir():
            continue
        if is_complete_book(d):
            complete += 1
        else:
            incomplete += 1
    return complete, incomplete


# ---------------------------------------------------------------------------
# Merging
# ---------------------------------------------------------------------------


@dataclass
class MergeGroup:
    key: str
    folders: list[Path] = field(default_factory=list)

    def canonical(self) -> Path:
        """Pick the folder the others merge into."""
        for f in self.folders:
            if f.name in config.PREFERRED_CATEGORIES:
                return f
        # Prefer a name without the مرقم آليا marker, then the fullest folder.
        base = [f for f in self.folders if not _MURAQQAM_RE.search(f.name)]
        pool = base or self.folders
        return max(pool, key=lambda f: count_books(f)[0])


def find_groups(root: Path) -> list[MergeGroup]:
    groups: dict[str, MergeGroup] = {}
    for d in sorted(root.iterdir()):
        if not d.is_dir():
            continue
        key = normalize(d.name)
        groups.setdefault(key, MergeGroup(key)).folders.append(d)
    return [g for g in groups.values() if len(g.folders) > 1]


def merge_book(src: Path, dest_cat: Path, dry: bool, log: list[str]) -> str:
    """Move book folder *src* into *dest_cat*; resolve duplicates.

    Returns 'moved', 'replaced', or 'removed-duplicate'.
    """
    dest = dest_cat / src.name
    if not dest.exists():
        log.append(f"  MOVE      {src.parent.name}/{src.name}  ->  {dest_cat.name}/")
        if not dry:
            shutil.move(str(src), str(dest))
        return "moved"
    # Duplicate book: keep the more complete copy.
    src_ok, dest_ok = is_complete_book(src), is_complete_book(dest)
    if src_ok and not dest_ok:
        log.append(f"  REPLACE   {dest_cat.name}/{dest.name} (incomplete) with copy "
                   f"from {src.parent.name}")
        if not dry:
            shutil.rmtree(dest, ignore_errors=True)
            shutil.move(str(src), str(dest))
        return "replaced"
    log.append(f"  DEDUPE    {src.parent.name}/{src.name} (kept {dest_cat.name}/)")
    if not dry:
        shutil.rmtree(src, ignore_errors=True)
    return "removed-duplicate"


def merge_all(root: Path, dry: bool) -> list[str]:
    log: list[str] = []
    for group in find_groups(root):
        canon = group.canonical()
        others = [f for f in group.folders if f != canon]
        log.append(f"MERGE GROUP [{group.key}] -> «{canon.name}»")
        for folder in others:
            for book in sorted(p for p in folder.iterdir() if p.is_dir()):
                merge_book(book, canon, dry, log)
            leftovers = [p for p in folder.iterdir()] if folder.exists() else []
            files_only = [p for p in leftovers if p.is_file()]
            if not dry:
                for f in files_only:  # stray files, e.g. old reports
                    f.unlink(missing_ok=True)
                if folder.exists() and not any(folder.iterdir()):
                    folder.rmdir()
                    log.append(f"  REMOVED empty folder «{folder.name}»")
            else:
                log.append(f"  (would remove folder «{folder.name}» when empty)")
    if not log:
        log.append("No near-matching category folders found — nothing to merge.")
    return log


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def build_report(root: Path) -> str:
    rows: list[tuple[str, int, int]] = []
    for d in sorted(root.iterdir()):
        if d.is_dir():
            complete, incomplete = count_books(d)
            rows.append((d.name, complete, incomplete))
    rows.sort(key=lambda r: r[1], reverse=True)
    total = sum(r[1] for r in rows)
    total_inc = sum(r[2] for r in rows)
    width = max((len(r[0]) for r in rows), default=10)

    lines = ["=" * 60, "Library Report", "=" * 60, ""]
    lines.append(f"{'Category':<{width}}  {'Books':>7}  {'Incomplete':>10}")
    lines.append("-" * (width + 22))
    for name, comp, inc in rows:
        lines.append(f"{name:<{width}}  {comp:>7}  {inc:>10}")
    lines += [
        "-" * (width + 22),
        f"Categories:        {len(rows)}",
        f"Total books:       {total}",
        f"Incomplete extras: {total_inc}",
        "=" * 60,
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Merge near-duplicate category folders and count books.")
    ap.add_argument("--root", default=str(config.DOWNLOAD_FOLDER),
                    help=f"library root (default {config.DOWNLOAD_FOLDER})")
    ap.add_argument("--dry-run", action="store_true",
                    help="show what would be merged without changing anything")
    ap.add_argument("--report-only", action="store_true",
                    help="skip merging, just count and report")
    args = ap.parse_args()

    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except AttributeError:
            pass

    root = Path(args.root)
    if not root.is_dir():
        sys.exit(f"Library root not found: {root}")

    if not args.report_only:
        print("Scanning for near-matching category folders ...\n")
        for line in merge_all(root, dry=args.dry_run):
            print(line)
        print()
        if args.dry_run:
            print("(dry run — nothing was changed)\n")

    report = build_report(root)
    print(report)
    if not args.dry_run:
        out = root / "library_report.txt"
        out.write_text(report + "\n", encoding="utf-8")
        print(f"\nReport saved to {out}")


if __name__ == "__main__":
    main()
