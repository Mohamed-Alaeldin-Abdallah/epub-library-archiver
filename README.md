# Async EPUB Library Archiver

A Python tool that builds a clean, resumable offline library from a public
online archive of Arabic books. It finds every category and book, downloads the
EPUBs, validates them, and saves each book's metadata in a UTF-8 text file.

> **For learning and personal use. No books, metadata or scraped data are
> included, and no site address is built in.** You choose the source, and you
> are responsible for having the right to download from it.

## Features

- Two kinds of source: a JavaScript site backed by a JSON API, and a
  server-rendered HTML site offering EPUB or RAR files
- Concurrent downloads with `asyncio` and `aiohttp`
- Resumes after interruption and never re-downloads finished books
- Windows-safe file names that keep the Arabic text
- Merging of category folders whose names are spelling variants
- Live progress display and separate success, error and skip logs

## Setup

```bash
pip install -r requirements.txt
copy sources.example.json sources.json     # Windows; use cp on Linux/macOS
```

Edit `sources.json` with your source and download folder. Git ignores this file.
The parsers expect particular page and JSON layouts, so another site may need
changes in `parser.py` or `html_source.py`.

```bash
python main.py                         # JSON API source
python html_source.py                  # HTML source (7-Zip needed for RAR files)
python main.py --category "TEXT"       # only matching categories
python merge_and_report.py --dry-run   # preview folder merging
python merge_and_report.py             # merge, remove duplicates, count books
python -m unittest discover tests      # offline tests
```

## Architecture

```
discovery -> crawl -> download -> validate -> normalise -> report
```

| Stage | Module | What it does |
|---|---|---|
| Discovery | `discovery.py` | Finds the JSON endpoints: JS bundle scan, then probing, then optional Playwright |
| Crawl | `crawler.py`, `parser.py` | Shared HTTP client, pagination, tolerant JSON parsing |
| HTML source | `html_source.py` | HTML parsing and extraction of EPUBs from RAR archives |
| Download | `downloader.py` | Streams to a `.part` file, renamed once complete |
| Validate | `downloader.py` | Checks size and ZIP signature; deletes bad files so the next run retries them |
| Normalise | `utils.py`, `merge_and_report.py` | Safe file names, Arabic category-name matching |
| Politeness | `robots.py`, `crawler.py` | robots.txt, global rate limit, `Retry-After` |
| State and logs | `state.py`, `logger.py`, `progress.py` | Atomic JSON state, UTF-8 logs, live display |

## Responsible scraping

- `robots.txt` is read for each host and obeyed, including `Crawl-delay`. If it
  cannot be read because of a server or network error, the tool stops.
- One global rate limit covers all workers (default: 2 requests per second).
- `Retry-After` pauses every worker. Other errors use exponential backoff.
- A 403 is treated as a refusal and is not retried.
- The user agent identifies the tool instead of posing as a browser.

## What broke and how it was fixed

**The site returned empty pages.** It was a JavaScript app, so the HTML had no
data. Guessing API routes also failed, because the backend used unusual field
names (`bookid`, `categoryname`). Recording the page's network traffic once with
Playwright revealed the endpoints, so crawling needs no browser.

**Some books silently went missing.** Logs from a partial run of about 5,700
books had 36 Windows "file in use" errors. Nearly every one had a success with
the same title at almost the same moment: different books shared a title and were
writing to one folder. Now the first book keeps the plain title and any other
gets its ID added. The state file is also checked, so a new run fetches the
missing ones.

**The delay did not limit the load.** It applied per worker, so ten workers
could still send around 40 requests per second. It was replaced with one limiter
shared by all workers.

**TLS certificate checks were off.** An early version disabled them. They are
now on.

## Known limitations

- Validation checks size and file signature, not the full EPUB structure.
- `html_source.py` and `merge_and_report.py` treat the same title in the same
  category as the same book, so different editions with identical titles can be
  dropped. Use `--dry-run` before merging.

## Legal

This project is not affiliated with any website. Free to read does not mean free
of copyright: modern works, critical editions and translations may be protected.
Follow the source's terms and your local law, and do not redistribute downloaded
books without permission.
