"""Logging setup: logs/download.log, logs/errors.log, logs/skipped.log.

All files are UTF-8. Console output is left to the rich progress display;
these loggers write to files only, in the block format required::

    [OK]
    فقه عام
    الروض المربع
    Downloaded successfully
"""
from __future__ import annotations

import logging
from pathlib import Path

from config import LOGS_FOLDER
from utils import ensure_dir

_FMT = logging.Formatter("%(asctime)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")


def _file_logger(name: str, filename: str) -> logging.Logger:
    """Create (once) a UTF-8 file logger writing to logs/*filename*."""
    logger = logging.getLogger(name)
    if logger.handlers:  # already configured
        return logger
    logger.setLevel(logging.INFO)
    logger.propagate = False
    ensure_dir(LOGS_FOLDER)
    handler = logging.FileHandler(Path(LOGS_FOLDER) / filename, encoding="utf-8")
    handler.setFormatter(_FMT)
    logger.addHandler(handler)
    return logger


download_log = _file_logger("gs.download", "download.log")
error_log = _file_logger("gs.errors", "errors.log")
skipped_log = _file_logger("gs.skipped", "skipped.log")


def _block(tag: str, category: str, book: str, message: str) -> str:
    return f"\n[{tag}]\n{category}\n{book}\n{message}\n"


def log_ok(category: str, book: str, message: str = "Downloaded successfully") -> None:
    """Record a successful download."""
    download_log.info(_block("OK", category, book, message))


def log_error(category: str, book_or_url: str, message: str) -> None:
    """Record a failure (also mirrored into download.log for a full audit)."""
    error_log.info(_block("ERROR", category, book_or_url, message))
    download_log.info(_block("ERROR", category, book_or_url, message))


def log_skipped(category: str, book: str, message: str = "Already downloaded") -> None:
    """Record a skipped (already complete) book."""
    skipped_log.info(_block("SKIP", category, book, message))
