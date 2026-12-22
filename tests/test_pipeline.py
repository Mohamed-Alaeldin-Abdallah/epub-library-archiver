"""Offline tests. Run from the project folder:  python -m unittest discover tests

All data is invented and served by a throwaway server on localhost.
"""
from __future__ import annotations

import argparse
import asyncio
import io
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config  # noqa: E402
import discovery  # noqa: E402
import html_source  # noqa: E402
import main  # noqa: E402
import merge_and_report  # noqa: E402
from crawler import HttpClient  # noqa: E402
from downloader import FolderClaims  # noqa: E402
from parser import Book, Category  # noqa: E402
from robots import RobotsError, parse_robots  # noqa: E402
from state import StateManager  # noqa: E402
from utils import sanitize_filename  # noqa: E402


def make_zip(name: str = "content.txt", data: bytes = b"x" * 3000) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, data)
    return buf.getvalue()


BOOKS = {1: "كتاب مكرر", 2: "كتاب مكرر", 3: "كتاب: ثالث", 4: "معطوب"}


class FakeLibrary:
    """A tiny site offering both a JSON API and HTML pages."""

    def __init__(self) -> None:
        self.robots = "User-agent: *\nDisallow: /private\n"
        self.times: list[float] = []
        self.files = 0
        self.throttled = False

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/{tail:.*}", self.handle)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.base = "http://127.0.0.1:%d" % site._server.sockets[0].getsockname()[1]

    async def handle(self, req: web.Request) -> web.Response:
        path = req.path
        if path == "/robots.txt":
            return web.Response(text=self.robots)
        self.times.append(time.monotonic())
        if path == "/throttle":
            if not self.throttled:
                self.throttled = True
                return web.Response(status=429, headers={"Retry-After": "1"})
            return web.json_response({"ok": True})
        if path == "/api/guest/categorytree":
            return web.json_response({"data": [
                {"categoryid": i, "categoryname": n, "books_count": c}
                for i, n, c in ((7, "الفقه", 4), (8, "ب", 0), (9, "ج", 0))]})
        if path == "/api/guest/book":
            if req.query["filter[categories.categoryid]"] != "7":
                return web.json_response({"data": [], "meta": {"last_page": 1}})
            page = int(req.query["page"])
            ids = [1, 2] if page == 1 else [3, 4]
            return web.json_response({
                "data": [{"bookid": i, "bookname": BOOKS[i]} for i in ids],
                "meta": {"last_page": 2}})
        if path.startswith("/api/guest/book/"):
            i = int(path.rsplit("/", 1)[1])
            return web.json_response({"data": {
                "bookid": i, "bookname": BOOKS[i], "isdownloadable": True,
                "author": [{"authorname": f"مؤلف {i}"}],
                "fileurl": f"{self.base}/storage/{i}.epub"}})
        if path.startswith("/storage/"):
            self.files += 1
            body = b"<html>error</html>" * 100 if "4" in path else make_zip()
            return web.Response(body=body)
        pages = {
            "/index.php/categories": '<li>(عدد الكتب: 3) '
                '<a href="/index.php/category/5">الحديث</a></li>',
            "/index.php/category/5": "".join(
                f'<a href="/index.php/book/{i}" title="ك{i}">ك{i}</a>'
                for i in (1, 2, 3)) + "(الصفحة 1 من 1)",
            "/index.php/book/1": '<title>ك1 • م</title><div>الكتاب: ك1</div>'
                '<a href="/epubs/1.epub">e</a>',
            "/index.php/book/2": '<title>ك2 • م</title><a href="/books/2.rar">r</a>',
            "/index.php/book/3": '<title>ك3 • م</title><a href="/books/3.rar">r</a>',
        }
        if path in pages:
            return web.Response(text=pages[path], content_type="text/html")
        files = {"/epubs/1.epub": make_zip(),
                 "/books/2.rar": make_zip("a.epub", make_zip()),
                 "/books/3.rar": make_zip("a.bok")}
        if path in files:
            self.files += 1
            return web.Response(body=files[path])
        return web.Response(status=404)


class SiteCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.site = FakeLibrary()
        await self.site.start()
        self.addAsyncCleanup(self.site.runner.cleanup)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.lib = self.root / "library"
        patch = mock.patch.multiple(
            config, BASE_URL=self.site.base, API_BASE_URL=self.site.base,
            HTML_BASE_URL=self.site.base, SOURCE_NAME="Test", REQUEST_INTERVAL=0.0,
            DOWNLOAD_FOLDER=self.lib, API_MAP_FILE=self.root / "api.json",
            RETRY_BACKOFF_BASE=0.0, RETRY_COUNT=1)
        patch.start()
        self.addCleanup(patch.stop)
        for target, value in (
                (discovery, {"_robots": discovery.RobotsGate()}),
                (html_source, {"SITE_BASE": self.site.base,
                               "CATEGORIES_URL": self.site.base + "/index.php/categories",
                               "STATE_FILE": self.root / "html_state.json"}),
                (main, {"StateManager": lambda: StateManager(self.root / "s.json")})):
            p = mock.patch.multiple(target, **value)
            p.start()
            self.addCleanup(p.stop)
        self.args = argparse.Namespace(workers=4, rediscover=False, category=None)

    async def test_api_source_end_to_end(self) -> None:
        self.assertEqual(await main.run(self.args), 2)  # book 4 is corrupt
        cat = self.lib / "الفقه"
        folders = {p.name for p in cat.iterdir() if list(p.glob("*.epub"))}
        self.assertEqual(len(folders), 3)
        self.assertEqual(len([f for f in folders if f.startswith("كتاب مكرر")]), 2)
        self.assertFalse(list(self.lib.rglob("*.part")))
        self.assertEqual(self.site.files, 4)
        await main.run(self.args)  # resume: only the corrupt book is retried
        self.assertEqual(self.site.files, 5)

    async def test_html_source_end_to_end(self) -> None:
        self.assertEqual(await html_source.run(self.args), 0)
        names = {p.name for p in (self.lib / "الحديث").iterdir()}
        self.assertEqual(names, {"ك1", "ك2"})  # ك3 is BOK-only
        before = self.site.files
        await html_source.run(self.args)
        self.assertEqual(self.site.files, before)

    async def test_robots_disallow_stops_request(self) -> None:
        async with HttpClient.make_session() as session:
            with self.assertRaises(RobotsError):
                await HttpClient(session).get_json(self.site.base + "/private/x")
        self.assertEqual(self.site.times, [])

    async def test_rate_limit_is_global(self) -> None:
        with mock.patch.object(config, "REQUEST_INTERVAL", 0.1):
            async with HttpClient.make_session() as session:
                client = HttpClient(session)
                url = self.site.base + "/api/guest/categorytree"
                await asyncio.gather(*(client.get_json(url) for _ in range(5)))
        self.assertGreaterEqual(self.site.times[-1] - self.site.times[0], 0.35)

    async def test_retry_after_is_honoured(self) -> None:
        async with HttpClient.make_session() as session:
            data = await HttpClient(session).get_json(self.site.base + "/throttle")
        self.assertEqual(data, {"ok": True})
        self.assertGreaterEqual(self.site.times[1] - self.site.times[0], 0.95)


class UnitTests(unittest.TestCase):
    def test_robots_status_rules(self) -> None:
        self.assertTrue(parse_robots(404, "").can_fetch("x", "http://a/b"))
        self.assertTrue(parse_robots(200, "<html>").can_fetch("x", "http://a/b"))
        with self.assertRaises(RobotsError):
            parse_robots(503, "")

    def test_filenames(self) -> None:
        self.assertEqual(sanitize_filename("الروض: شرح؟*"), "الروض شرح؟")
        self.assertEqual(sanitize_filename("CON"), "_CON")

    def test_missing_source_is_explained(self) -> None:
        with self.assertRaises(SystemExit):
            config.require("", "api_site.base_url")

    def test_old_state_repairs_lost_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state = StateManager(Path(td) / "s.json")
            state.mark_downloaded("1", "ق", "ك", "existing")
            state.mark_downloaded("2", "ق", "ك", "http://x/2.epub")
            claims = FolderClaims(state)
            first, second = (Book(i, "ك", Category(1, "ق")) for i in (1, 2))
            claims.claim(first)
            claims.claim(second)
        self.assertEqual(first.folder_name, "ك [1]")
        self.assertIsNone(second.folder_name)

    def test_merge_prefers_configured_name(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.object(
                config, "PREFERRED_CATEGORIES", {"الفقه الحنفي"}):
            root = Path(td)
            for cat, book in (("فقه حنفي", "أ"), ("فقه حنفي", "ب"),
                              ("الفقه الحنفي", "أ")):
                d = root / cat / book
                d.mkdir(parents=True)
                (d / "x.epub").write_bytes(make_zip())
                (d / "x.txt").write_text("m", encoding="utf-8")
            merge_and_report.merge_all(root, dry=False)
            self.assertEqual([p.name for p in root.iterdir()], ["الفقه الحنفي"])
            self.assertIn("Total books:       2", merge_and_report.build_report(root))


if __name__ == "__main__":
    unittest.main()
