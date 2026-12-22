"""Async crawler: discovers every category, every book, every page.

Uses a shared aiohttp session with polite rate limiting and retrying.
No URL is hardcoded — endpoints come from :mod:`discovery`.
"""
from __future__ import annotations

import asyncio
import random
from typing import Any, AsyncIterator

import aiohttp

import config
from discovery import ApiMap
from logger import error_log
from parser import Book, Category, parse_books_page, parse_categories, parse_pagination
from robots import RobotsGate

# HTTP status codes worth retrying (429 = rate limited, 5xx = server side).
_RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}


class HttpClient:
    """Shared aiohttp wrapper: headers, throttling, retries with backoff."""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session
        self._throttle = asyncio.Semaphore(config.MAX_WORKERS)
        self._robots = RobotsGate()
        self._slot_lock = asyncio.Lock()
        self._next_slot = 0.0

    @staticmethod
    def make_session() -> aiohttp.ClientSession:
        """Build the configured ClientSession (call inside a running loop)."""
        return aiohttp.ClientSession(
            headers=dict(config.HEADERS),
            timeout=aiohttp.ClientTimeout(total=config.TIMEOUT),
            connector=aiohttp.TCPConnector(limit=config.MAX_WORKERS * 2),
        )

    async def _check_robots(self, url: str) -> None:
        """Raise RobotsError if robots.txt does not allow *url*."""
        if self._robots.is_cached(url):
            self._robots.check(url)
        else:  # first request to this host: fetch without blocking the loop
            await asyncio.to_thread(self._robots.check, url)

    async def _wait_turn(self, url: str) -> None:
        """Space out requests globally, however many workers are running."""
        interval = max(config.REQUEST_INTERVAL, self._robots.crawl_delay(url))
        async with self._slot_lock:
            loop = asyncio.get_running_loop()
            # Loop: a Retry-After pause may arrive while we are sleeping.
            while (wait := self._next_slot - loop.time()) > 0:
                await asyncio.sleep(wait)
            self._next_slot = loop.time() + interval

    def _honour_retry_after(self, resp: aiohttp.ClientResponse) -> None:
        """Pause every worker when the server asks for it."""
        value = resp.headers.get("Retry-After", "")
        if value.isdigit():
            pause = min(float(value), config.RETRY_AFTER_MAX)
            self._next_slot = max(
                self._next_slot, asyncio.get_running_loop().time() + pause)

    async def get_json(self, url: str) -> Any:
        """GET *url* expecting JSON, with retries. Returns None on final failure."""
        return await self._request(url, want="json")

    async def get_bytes_to(self, url: str, sink) -> int:
        """Stream *url* into *sink* (an open binary file). Returns bytes written.

        Raises the last exception if all retries fail.
        """
        await self._check_robots(url)
        last_exc: BaseException | None = None
        for attempt in range(config.RETRY_COUNT + 1):
            if attempt:
                await self._backoff(attempt)
            try:
                async with self._throttle:
                    await self._wait_turn(url)
                    async with self._session.get(url, allow_redirects=True) as resp:
                        if resp.status in _RETRYABLE_STATUS:
                            self._honour_retry_after(resp)
                            raise aiohttp.ClientResponseError(
                                resp.request_info, resp.history,
                                status=resp.status, message=f"HTTP {resp.status}",
                            )
                        resp.raise_for_status()
                        written = 0
                        sink.seek(0)
                        sink.truncate()
                        async for chunk in resp.content.iter_chunked(64 * 1024):
                            sink.write(chunk)
                            written += len(chunk)
                        return written
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                last_exc = exc
                if isinstance(exc, aiohttp.ClientResponseError) and \
                        exc.status not in _RETRYABLE_STATUS:
                    break  # 403, 404 etc. -- retrying will not help
        assert last_exc is not None
        raise last_exc

    async def _request(self, url: str, want: str) -> Any:
        await self._check_robots(url)
        last_exc: BaseException | None = None
        for attempt in range(config.RETRY_COUNT + 1):
            if attempt:
                await self._backoff(attempt)
            try:
                async with self._throttle:
                    await self._wait_turn(url)
                    async with self._session.get(url, allow_redirects=True) as resp:
                        if resp.status in _RETRYABLE_STATUS:
                            self._honour_retry_after(resp)
                            raise aiohttp.ClientResponseError(
                                resp.request_info, resp.history,
                                status=resp.status, message=f"HTTP {resp.status}",
                            )
                        if resp.status in (403, 404):
                            error_log.info(
                                f"\n[ERROR]\n-\n{url}\nHTTP {resp.status}\n")
                            return None
                        resp.raise_for_status()
                        if want == "json":
                            return await resp.json(content_type=None)
                        return await resp.text()
            except (aiohttp.ClientError, asyncio.TimeoutError,
                    ConnectionResetError, OSError) as exc:
                last_exc = exc
        error_log.info(f"\n[ERROR]\n-\n{url}\n{last_exc}\n")
        return None

    @staticmethod
    async def _backoff(attempt: int) -> None:
        """Exponential backoff with jitter: 2, 4, 8, ... capped."""
        delay = min(config.RETRY_BACKOFF_BASE ** attempt, config.RETRY_BACKOFF_MAX)
        await asyncio.sleep(delay + random.uniform(0, 1))


class Crawler:
    """Walks the whole library: categories -> paginated book lists -> details."""

    def __init__(self, client: HttpClient, api_map: ApiMap) -> None:
        self._client = client
        self._api = api_map

    async def fetch_categories(self) -> list[Category]:
        """Discover every category/section in the library."""
        data = await self._client.get_json(self._api.categories_url)
        cats = parse_categories(data) if data else []
        if not cats:
            raise RuntimeError(
                f"No categories returned by {self._api.categories_url}. "
                "Delete api_map.json to force re-discovery."
            )
        return cats

    async def iter_books(self, category: Category) -> AsyncIterator[list[Book]]:
        """Yield successive pages of books for *category*.

        Pagination is auto-detected from the payload; if the API exposes no
        pagination metadata, pages are fetched until an empty one appears.
        """
        page = 1
        seen_ids: set[str] = set()
        last_page: int | None = None
        while True:
            url = self._api.category_books_url.format(id=category.id, page=page)
            data = await self._client.get_json(url)
            if data is None:
                break
            books = parse_books_page(data, category)
            # De-duplicate across pages (guards against broken pagination).
            fresh = [b for b in books if str(b.id) not in seen_ids]
            seen_ids.update(str(b.id) for b in fresh)
            if fresh:
                yield fresh
            if last_page is None:
                last_page, _ = parse_pagination(data, len(books))
            if last_page is not None:
                if page >= last_page:
                    break
            elif not fresh:
                break  # empty/duplicate page => end reached
            page += 1

    async def fetch_book_detail(self, book: Book) -> dict[str, Any]:
        """Fetch the book-detail payload (full metadata + file link)."""
        url = self._api.book_url.format(id=book.id)
        data = await self._client.get_json(url)
        if isinstance(data, dict):
            inner = data.get("data") if isinstance(data.get("data"), dict) else data
            book.detail = inner
            return inner
        return {}
