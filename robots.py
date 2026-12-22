"""robots.txt support shared by every module that makes HTTP requests.

Follows RFC 9309: a missing file (HTTP 4xx) means no restrictions, while an
unreachable one (HTTP 5xx or a network failure) means "do not crawl".
"""
from __future__ import annotations

import threading
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import requests

import config


class RobotsError(RuntimeError):
    """Raised when robots.txt forbids a URL or cannot be checked."""


def parse_robots(status: int, text: str) -> RobotFileParser:
    """Turn a robots.txt response into a parser."""
    parser = RobotFileParser()
    if 200 <= status < 300:
        parser.parse(text.splitlines())
    elif 400 <= status < 500 and status != 429:
        parser.parse([])  # no robots.txt: everything is allowed
    else:
        raise RobotsError(f"robots.txt unavailable (HTTP {status})")
    return parser


class RobotsGate:
    """Fetches robots.txt once per host and answers permission checks."""

    def __init__(self) -> None:
        self._parsers: dict[str, RobotFileParser] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _host(url: str) -> str:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc}"

    def is_cached(self, url: str) -> bool:
        return self._host(url) in self._parsers

    def _parser_for(self, url: str) -> RobotFileParser:
        host = self._host(url)
        with self._lock:
            if host not in self._parsers:
                try:
                    resp = requests.get(
                        f"{host}/robots.txt", timeout=config.TIMEOUT,
                        headers={"User-Agent": config.USER_AGENT})
                except requests.RequestException as exc:
                    raise RobotsError(
                        f"Could not read {host}/robots.txt: {exc}") from exc
                resp.encoding = "utf-8"
                self._parsers[host] = parse_robots(resp.status_code, resp.text)
            return self._parsers[host]

    def check(self, url: str) -> None:
        """Raise :class:`RobotsError` if *url* must not be fetched."""
        if not self._parser_for(url).can_fetch(config.USER_AGENT, url):
            raise RobotsError(f"robots.txt disallows {url}")

    def crawl_delay(self, url: str) -> float:
        """Return the host's Crawl-delay in seconds (0 if none)."""
        return float(self._parser_for(url).crawl_delay(config.USER_AGENT) or 0)
