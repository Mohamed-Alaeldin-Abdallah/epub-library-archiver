"""EPUB library downloader — entry point.

Run ``python main.py`` and it will:

1. discover the site's JSON API automatically (cached in api_map.json)
2. discover all categories
3. discover every book (auto-paginated)
4. download every EPUB + metadata txt concurrently, at a polite global rate
5. show live progress, log everything, and resume automatically if interrupted

Options:
    --workers N     override MAX_WORKERS
    --rediscover    ignore api_map.json and re-run API discovery
    --category STR  only download categories whose name contains STR
"""
from __future__ import annotations

import argparse
import asyncio
import sys

import config
from crawler import Crawler, HttpClient
from discovery import discover_api
from downloader import Downloader, Outcome, is_complete
from logger import log_skipped
from progress import ProgressDisplay
from robots import RobotsError
from state import StateManager
from utils import ensure_dir


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Download EPUBs from the configured API source.")
    ap.add_argument("--workers", type=int, default=None,
                    help=f"concurrent downloads (default {config.MAX_WORKERS})")
    ap.add_argument("--rediscover", action="store_true",
                    help="force API re-discovery (ignore api_map.json)")
    ap.add_argument("--category", default=None,
                    help="only process categories whose name contains this text")
    return ap.parse_args()


async def run(args: argparse.Namespace) -> int:
    """Main pipeline. Returns process exit code."""
    if args.workers:
        config.MAX_WORKERS = args.workers
    ensure_dir(config.DOWNLOAD_FOLDER)

    # -- 0. API discovery (blocking, runs once, cached) ---------------------
    print("Discovering API endpoints ...")
    api_map = await asyncio.to_thread(discover_api, args.rediscover)
    print(f"API base: {api_map.api_base}  (via {api_map.discovered_via})")

    state = StateManager()
    categories_seen = 0

    session = HttpClient.make_session()
    try:
        client = HttpClient(session)
        crawler = Crawler(client, api_map)
        downloader = Downloader(client, crawler, state, api_map.api_base)

        # -- 1. categories ---------------------------------------------------
        categories = await crawler.fetch_categories()
        if args.category:
            categories = [c for c in categories if args.category in c.name]
        categories_seen = len(categories)
        total_declared = sum(c.books_count or 0 for c in categories)
        print(f"Found {categories_seen} categories, "
              f"~{total_declared or 'unknown'} books declared.")

        with ProgressDisplay() as display:
            display.set_total(total_declared or 0,
                              already_done=0)
            sem = asyncio.Semaphore(config.MAX_WORKERS)
            books_found = 0

            async def handle(book) -> None:
                async with sem:
                    display.set_current_book(book.title)
                    result = await downloader.process(book)
                    display.book_finished(result.outcome.value)

            # -- 2-4. walk categories, stream pages into worker tasks -------
            for cat in categories:
                display.start_category(cat.name, cat.books_count or 0)
                pending: list[asyncio.Task] = []
                async for page_books in crawler.iter_books(cat):
                    books_found += len(page_books)
                    # Keep the total honest if declared counts were missing.
                    if books_found > display.stats.total_books:
                        display.set_total(books_found,
                                          display.stats.already_done)
                    for book in page_books:
                        downloader.claims.claim(book)
                        # Cheap duplicate check before spawning a task.
                        if state.is_downloaded(str(book.id)) and is_complete(book):
                            log_skipped(cat.name, book.title)
                            display.book_finished(Outcome.SKIPPED.value)
                            continue
                        pending.append(asyncio.create_task(handle(book)))
                if pending:
                    await asyncio.gather(*pending)

            display.print_summary(categories_seen)
            failed = display.stats.failed
    finally:
        await session.close()
        state.flush()

    return 1 if categories_seen == 0 else (0 if not failed else 2)


def main() -> None:
    args = parse_args()
    # Windows consoles need utf-8 for Arabic titles.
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
        print("\nInterrupted — progress saved. Run `python main.py` again "
              "to resume exactly where you stopped.")
        sys.exit(130)


if __name__ == "__main__":
    main()
