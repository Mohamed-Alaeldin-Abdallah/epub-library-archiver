"""Rich live progress display in the requested banner format::

    ====================================================
    Category:      فقه عام
    Books:         1508
    Downloaded:    351 / 1508
    Overall:       8324 / 34738
    Speed:         18 books/min
    ETA:           12h 34m
    Current Book:  الروض المربع
    ====================================================
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.progress import (
    BarColumn, Progress, TaskProgressColumn, TextColumn, TimeElapsedColumn,
)
from rich.table import Table
from rich.text import Text

from utils import format_duration


@dataclass
class Stats:
    """Run counters shared with the final summary."""

    total_books: int = 0
    processed: int = 0       # downloaded + skipped + failed this run
    downloaded: int = 0
    skipped: int = 0
    failed: int = 0
    already_done: int = 0    # completed in previous runs (resume offset)
    started_at: float = field(default_factory=time.monotonic)

    @property
    def overall_done(self) -> int:
        return self.already_done + self.processed

    @property
    def speed_per_min(self) -> float:
        elapsed = max(time.monotonic() - self.started_at, 1e-6)
        return self.processed / elapsed * 60

    @property
    def eta_seconds(self) -> float | None:
        remaining = self.total_books - self.overall_done
        if remaining <= 0 or self.speed_per_min <= 0:
            return None
        return remaining / (self.speed_per_min / 60)


class ProgressDisplay:
    """Live-updating banner + progress bar (safe to use from async code)."""

    def __init__(self) -> None:
        self.console = Console()
        self.stats = Stats()
        self._category = "-"
        self._category_total = 0
        self._category_done = 0
        self._current_book = "-"
        self._bar = Progress(
            TextColumn("[bold blue]Overall"),
            BarColumn(bar_width=40),
            TaskProgressColumn(),
            TimeElapsedColumn(),
            console=self.console,
        )
        self._bar_task = self._bar.add_task("overall", total=1)
        self._live = Live(self._render(), console=self.console,
                          refresh_per_second=4)

    # -- lifecycle ------------------------------------------------------

    def __enter__(self) -> "ProgressDisplay":
        self._live.__enter__()
        return self

    def __exit__(self, *exc) -> None:
        self._live.__exit__(*exc)

    # -- updates ----------------------------------------------------------

    def set_total(self, total: int, already_done: int) -> None:
        self.stats.total_books = total
        self.stats.already_done = already_done
        self._bar.update(self._bar_task, total=total, completed=already_done)
        self._refresh()

    def start_category(self, name: str, total_books: int, done: int = 0) -> None:
        self._category = name
        self._category_total = total_books
        self._category_done = done
        self._refresh()

    def set_current_book(self, title: str) -> None:
        self._current_book = title
        self._refresh()

    def book_finished(self, outcome: str) -> None:
        self.stats.processed += 1
        self._category_done += 1
        if outcome == "downloaded":
            self.stats.downloaded += 1
        elif outcome == "skipped":
            self.stats.skipped += 1
        else:
            self.stats.failed += 1
        self._bar.update(self._bar_task, completed=self.stats.overall_done)
        self._refresh()

    # -- rendering ----------------------------------------------------------

    def _render(self) -> Group:
        s = self.stats
        eta = s.eta_seconds
        table = Table.grid(padding=(0, 2))
        table.add_column(style="bold cyan", justify="left")
        table.add_column(style="white", justify="left")
        table.add_row("Category:", self._category)
        table.add_row("Books:", str(self._category_total or "-"))
        table.add_row("Downloaded:",
                      f"{self._category_done} / {self._category_total or '?'}")
        table.add_row("Overall:", f"{s.overall_done} / {s.total_books or '?'}")
        table.add_row("Speed:", f"{s.speed_per_min:.0f} books/min")
        table.add_row("ETA:", format_duration(eta) if eta else "-")
        table.add_row("Current Book:", self._current_book)
        table.add_row("", Text(
            f"ok {s.downloaded}  skip {s.skipped}  fail {s.failed}",
            style="dim"))
        return Group(Panel(table, title="EPUB Library Downloader",
                           border_style="green"), self._bar)

    def _refresh(self) -> None:
        self._live.update(self._render())

    # -- final summary --------------------------------------------------

    def print_summary(self, categories: int) -> None:
        s = self.stats
        elapsed = time.monotonic() - s.started_at
        self.console.print()
        self.console.print("=" * 30)
        self.console.print("[bold green]Finished[/bold green]")
        self.console.print(f"Categories:     {categories}")
        self.console.print(f"Books Found:    {s.total_books}")
        self.console.print(f"Downloaded:     {s.downloaded}")
        self.console.print(f"Skipped:        {s.skipped}")
        self.console.print(f"Failed:         {s.failed}")
        self.console.print(f"Elapsed:        {format_duration(elapsed)}")
        self.console.print(f"Average Speed:  {s.speed_per_min:.0f} books/min")
        self.console.print("=" * 30)
