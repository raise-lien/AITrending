"""
RSS / API / scrape fetcher — reads feeds.json, upserts into SQLite.
Supports: enabled flag, type=rss|api|scrape, use_curl for Cloudflare bypass,
per-source non-fatal errors, dry-run mode.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser

import feedparser
import httpx

from db import init_db, get_db, update_fts_for_item

FEEDS_PATH = os.path.join(os.path.dirname(__file__), "feeds.json")
UA = "Mozilla/5.0 (compatible; AITrending/1.0; +https://github.com/raise-lien/AITrending)"
DEFAULT_MAX_ITEMS = 40
# 0 means keep every item the feed returns, then cap by max_items.
# A short age window hid quiet sources such as personal blogs.
DEFAULT_MAX_AGE_DAYS = 0
# Fetch a page excerpt for every kept item that arrived without a summary.
SUMMARY_FETCH_LIMIT = 40
SUMMARY_FETCH_WORKERS = 6
CATEGORY_STALE_AFTER_DAYS = {
    "开源热榜": 14,
    "学术论文": 14,
    "行业媒体": 21,
    "中文媒体": 21,
    "Newsletter": 30,
    "AI 公司博客": 45,
    "AI 安全": 60,
    "学术研究": 180,
    "个人博客": 240,
}
DEFAULT_STALE_AFTER_DAYS = 45


def load_feeds(include_disabled: bool = False):
    with open(FEEDS_PATH, encoding="utf-8") as f:
        feeds = json.load(f)
    if include_disabled:
        return feeds
    return [f for f in feeds if f.get("enabled", True) is not False]


def _parse_ts(entry):
    """Extract ISO timestamp from feedparser entry. Returns None if unparseable or invalid."""
    ts = None
    if hasattr(entry, "published_parsed") and entry.published_parsed:
        try:
            dt = time.struct_time(entry.published_parsed)
            ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", dt)
        except Exception:
            pass
    if not ts and hasattr(entry, "published") and entry.published:
        try:
            dt = parsedate_to_datetime(entry.published)
            ts = dt.isoformat()
        except Exception:
            pass
    if ts:
        year_part = ts[:4]
        if ts < "2000-01-01" or year_part == "0001":
            return None
    return ts


def _extract_summary(entry):
    """Extract summary from entry, trying multiple fields."""
    summary = getattr(entry, "summary", None) or entry.get("summary") or entry.get("description")
    if not summary:
        content = getattr(entry, "content", None) or entry.get("content")
        if content and isinstance(content, list) and len(content) > 0:
            summary = content[0].get("value", "")
    if summary:
        summary = _strip_html(summary)
    if summary and len(summary) > 2000:
        summary = summary[:2000]
    return summary or None


def _strip_html(text: str | None) -> str:
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    text = unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _looks_like_html(text: str) -> bool:
    head = (text or "").lstrip()[:200].lower()
    return head.startswith("<!doctype html") or head.startswith("<html")


class _ParagraphParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.paragraphs: list[str] = []
        self._buf = ""
        self._in_p = False
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "nav", "header", "footer"):
            self._skip += 1
        if tag == "p" and self._skip == 0:
            self._in_p = True
            self._buf = ""

    def handle_endtag(self, tag):
        if tag in ("script", "style", "nav", "header", "footer") and self._skip:
            self._skip -= 1
        if tag == "p" and self._in_p:
            text = re.sub(r"\s+", " ", self._buf).strip()
            if text:
                self.paragraphs.append(text)
            self._in_p = False

    def handle_data(self, data):
        if self._in_p and self._skip == 0:
            self._buf += data


_GENERIC_DESCRIPTIONS = (
    "a blog post by",
    "we're on a journey to advance and democratize artificial intelligence",
    "we are on a journey to advance and democratize artificial intelligence",
)


def _is_generic_description(text: str) -> bool:
    low = (text or "").strip().lower().replace("’", "'").replace("‘", "'")
    return any(low.startswith(prefix) or prefix in low for prefix in _GENERIC_DESCRIPTIONS)


def _article_html(html: str) -> str:
    """Prefer the article body when a page wraps it in a known container."""
    match = re.search(
        r'class="[^"]*blog-content[^"]*"[^>]*>([\s\S]+)',
        html or "",
        flags=re.I,
    )
    return match.group(1) if match else (html or "")


def _summary_from_html(html: str) -> str | None:
    """Pick a short article excerpt. Skip generic site chrome."""
    meta = re.search(
        r'<meta[^>]+(?:property|name)=["\'](?:og:)?description["\'][^>]+content=["\']([^"\']+)',
        html or "",
        flags=re.I,
    )
    if not meta:
        meta = re.search(
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\'](?:og:)?description["\']',
            html or "",
            flags=re.I,
        )
    if meta:
        desc = unescape(meta.group(1)).strip()
        if len(desc) >= 40 and not _is_generic_description(desc):
            return desc[:500]

    parser = _ParagraphParser()
    try:
        parser.feed(_article_html(html or ""))
    except Exception:
        return None
    for para in parser.paragraphs:
        low = para.lower()
        if len(para) < 80:
            continue
        if any(token in low for token in (
            "sign up", "log in", "ctrl k", "subscribe", "upvote", "back to articles",
        )):
            continue
        return para[:500]
    return None


def _fetch_page_summary(url: str) -> str | None:
    """Best-effort excerpt. One short request; never retry or block the feed."""
    if not url or not url.startswith("http"):
        return None
    try:
        with httpx.Client(
            timeout=8,
            follow_redirects=True,
            headers={"User-Agent": UA, "Accept": "text/html,application/xhtml+xml"},
        ) as client:
            resp = client.get(url)
            resp.raise_for_status()
            html = resp.text
    except Exception:
        return None
    return _summary_from_html(html)


def _within_window(published_ts: str | None, max_age_days: int) -> bool:
    if max_age_days <= 0 or not published_ts:
        return True
    try:
        stamp = published_ts.replace("Z", "+00:00")
        dt = datetime.fromisoformat(stamp)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except Exception:
        return True
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
    return dt >= cutoff


def _feed_limits(feed: dict) -> tuple[int, int]:
    try:
        max_items = int(feed.get("max_items", DEFAULT_MAX_ITEMS))
    except (TypeError, ValueError):
        max_items = DEFAULT_MAX_ITEMS
    try:
        max_age = int(feed.get("max_age_days", DEFAULT_MAX_AGE_DAYS))
    except (TypeError, ValueError):
        max_age = DEFAULT_MAX_AGE_DAYS
    return max(1, max_items), max(0, max_age)


def stale_after_days(feed: dict) -> int:
    """Days after which a successful fetch is still treated as stale."""
    if "stale_after_days" in feed:
        try:
            return max(1, int(feed.get("stale_after_days")))
        except (TypeError, ValueError):
            pass
    category = feed.get("category") or ""
    return CATEGORY_STALE_AFTER_DAYS.get(category, DEFAULT_STALE_AFTER_DAYS)


def newest_published_ts(items: list[dict]) -> str | None:
    stamps = [item.get("published_ts") or "" for item in items if item.get("published_ts")]
    return max(stamps) if stamps else None


def is_feed_stale(newest_ts: str | None, max_age_days: int, now: datetime | None = None) -> bool:
    if not newest_ts or max_age_days <= 0:
        return False
    try:
        stamp = newest_ts.replace("Z", "+00:00")
        dt = datetime.fromisoformat(stamp)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except Exception:
        return False
    current = now or datetime.now(timezone.utc)
    return dt < current - timedelta(days=max_age_days)


def _log_fetch(conn, feed_name, url, status, error, entry_count, new_count):
    conn.execute(
        """INSERT INTO fetch_log (feed_name, url, status, error, entry_count, new_count, fetched_at)
           VALUES (?, ?, ?, ?, ?, ?, datetime('now'))""",
        (feed_name, url, status, error, entry_count, new_count),
    )
    conn.commit()


def _http_get(url: str, use_curl: bool = False, accept: str | None = None) -> str:
    """GET url text; optionally via curl subprocess (Cloudflare TLS fingerprint)."""
    accept = accept or "application/rss+xml, application/atom+xml, application/xml, text/xml, */*"
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            if use_curl:
                result = subprocess.run(
                    [
                        "curl", "-fsSL",
                        "-A", UA,
                        "-H", f"Accept: {accept}",
                        "--max-time", "20",
                        url,
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if result.returncode != 0:
                    raise RuntimeError(result.stderr.strip() or f"curl exit {result.returncode}")
                return result.stdout

            with httpx.Client(timeout=20, follow_redirects=True, headers={"User-Agent": UA, "Accept": accept}) as client:
                resp = client.get(url)
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                resp.raise_for_status()
                return resp.text
        except Exception as e:
            last_error = e
            if attempt < 2 and not use_curl:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
    raise last_error or RuntimeError(f"failed to fetch {url}")


def upsert_item(feed_name: str, item: dict) -> bool:
    """
    Upsert one item dict with keys: title, link, guid, summary, published, published_ts.
    Returns True if newly inserted.
    """
    guid = item.get("guid") or item.get("link") or ""
    if not guid:
        return False
    title = item.get("title") or "(no title)"
    link = item.get("link") or ""
    published = item.get("published")
    published_ts = item.get("published_ts")
    summary = item.get("summary")

    conn = get_db()
    inserted = False
    changed = False
    item_id = None
    try:
        existing = conn.execute(
            "SELECT id, title, summary, published_ts FROM items WHERE guid = ?", (guid,)
        ).fetchone()
        if existing:
            item_id = existing["id"]
            changed = (
                existing["title"] != title
                or existing["summary"] != summary
                or existing["published_ts"] != published_ts
            )
            if changed:
                conn.execute(
                    """UPDATE items SET title=?, summary=?, published=?, published_ts=?
                       WHERE guid=?""",
                    (title, summary, published, published_ts, guid),
                )
        else:
            cursor = conn.execute(
                """INSERT INTO items (feed_name, title, link, published, published_ts, summary, guid)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (feed_name, title, link, published, published_ts, summary, guid),
            )
            item_id = cursor.lastrowid
            inserted = True
            changed = True
        conn.commit()
    finally:
        conn.close()

    # FTS uses its own connection. Commit and close first so the write lock is free.
    if changed and item_id is not None:
        update_fts_for_item(item_id, title, summary)
    return inserted


def _arxiv_category(url: str) -> str | None:
    match = re.search(r"arxiv\.org/(?:rss|api)/(?:rss/)?([a-z\-]+\.[A-Za-z]{2})", url or "")
    if match:
        return match.group(1)
    match = re.search(r"arxiv\.org/rss/([a-z\-]+\.[A-Za-z]{2})", url or "")
    return match.group(1) if match else None


def _fetch_arxiv_api(category: str, limit: int) -> list[dict]:
    """Fallback when the daily RSS is empty (weekends) or blocked."""
    api = (
        "https://export.arxiv.org/api/query?"
        f"search_query=cat:{category}&sortBy=submittedDate&sortOrder=descending&max_results={limit}"
    )
    text = _http_get(api, accept="application/atom+xml, application/xml, */*")
    parsed = feedparser.parse(text)
    items = []
    for entry in parsed.entries:
        link = getattr(entry, "link", "") or ""
        guid = entry.get("id") or link
        if not guid:
            continue
        published = getattr(entry, "published", None) or getattr(entry, "updated", None)
        items.append({
            "title": re.sub(r"\s+", " ", getattr(entry, "title", "") or "(no title)").strip(),
            "link": link,
            "guid": guid,
            "published": published,
            "published_ts": _parse_ts(entry) or _parse_updated(entry),
            "summary": _extract_summary(entry),
        })
    return items


def _parse_updated(entry):
    if hasattr(entry, "updated_parsed") and entry.updated_parsed:
        try:
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", entry.updated_parsed)
        except Exception:
            return None
    return None


def _entries_from_rss(feed: dict) -> list[dict]:
    url = feed["url"]
    use_curl = bool(feed.get("use_curl") or feed.get("useCurl"))
    text = _http_get(url, use_curl=use_curl)
    if _looks_like_html(text):
        raise RuntimeError("response is HTML, not a feed")
    parsed = feedparser.parse(text)
    if parsed.bozo and not parsed.entries:
        raise RuntimeError(f"feed parse failed: {parsed.bozo_exception}")

    items = []
    for entry in parsed.entries:
        guid = entry.get("id") or entry.get("link") or ""
        if not guid:
            continue
        items.append({
            "title": getattr(entry, "title", "(no title)"),
            "link": getattr(entry, "link", ""),
            "guid": guid,
            "published": getattr(entry, "published", None),
            "published_ts": _parse_ts(entry),
            "summary": _extract_summary(entry),
        })

    category = _arxiv_category(url)
    if category and not items:
        print(f"[WARN] {feed['name']}: RSS empty, falling back to arXiv API")
        items = _fetch_arxiv_api(category, _feed_limits(feed)[0])
    return items


def _prepare_items(feed: dict, items: list[dict], fetch_summaries: bool) -> list[dict]:
    max_items, max_age = _feed_limits(feed)
    items = sorted(
        items,
        key=lambda item: item.get("published_ts") or "",
        reverse=True,
    )
    kept = []
    for item in items:
        if not _within_window(item.get("published_ts"), max_age):
            continue
        kept.append(item)
        if len(kept) >= max_items:
            break
    if fetch_summaries:
        _fill_missing_summaries(kept)
    return kept


def _fill_missing_summaries(items: list[dict]) -> None:
    """Fill empty summaries from article pages, with a small worker pool."""
    missing = [
        item for item in items
        if not (item.get("summary") or "").strip() and (item.get("link") or "").startswith("http")
    ][:SUMMARY_FETCH_LIMIT]
    if not missing:
        return

    def _fill(item: dict) -> None:
        filled = _fetch_page_summary(item.get("link") or "")
        if filled:
            item["summary"] = filled

    if len(missing) == 1:
        _fill(missing[0])
        return

    from concurrent.futures import ThreadPoolExecutor
    workers = min(SUMMARY_FETCH_WORKERS, len(missing))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(_fill, missing))


def fetch_rss_feed(feed: dict) -> int:
    """Fetch one RSS feed. Returns new item count."""
    feed_name = feed["name"]
    url = feed["url"]

    try:
        items = _prepare_items(feed, _entries_from_rss(feed), fetch_summaries=True)
    except Exception as e:
        # arXiv RSS can 403 on export.arxiv.org; the API still works.
        category = _arxiv_category(url)
        if category:
            try:
                items = _prepare_items(
                    feed,
                    _fetch_arxiv_api(category, _feed_limits(feed)[0]),
                    fetch_summaries=False,
                )
            except Exception as api_error:
                conn = get_db()
                try:
                    _log_fetch(conn, feed_name, url, "error", str(api_error), 0, 0)
                finally:
                    conn.close()
                raise api_error from e
        else:
            conn = get_db()
            try:
                _log_fetch(conn, feed_name, url, "error", str(e), 0, 0)
            finally:
                conn.close()
            raise

    new = 0
    for item in items:
        if upsert_item(feed_name, item):
            new += 1

    print(f"[OK] {feed_name}: {new} new / {len(items)} kept")
    conn = get_db()
    try:
        _log_fetch(conn, feed_name, url, "ok", None, len(items), new)
    finally:
        conn.close()
    return new


def fetch_special_feed(feed: dict) -> int:
    """Fetch non-RSS source via special_sources."""
    from special_sources import fetch_special

    feed_name = feed["name"]
    url = feed.get("url", "")
    try:
        items = fetch_special(feed)
    except Exception as e:
        conn = get_db()
        try:
            _log_fetch(conn, feed_name, url, "error", str(e), 0, 0)
        finally:
            conn.close()
        raise

    items = _prepare_items(feed, items, fetch_summaries=False)
    new = 0
    for it in items:
        if upsert_item(feed_name, it):
            new += 1

    print(f"[OK] {feed_name}: {new} new / {len(items)} kept")
    conn = get_db()
    try:
        _log_fetch(conn, feed_name, url, "ok", None, len(items), new)
    finally:
        conn.close()
    return new


def fetch_one(feed_name: str, url: str) -> int:
    """Back-compat: fetch by name+url looking up feeds.json, else treat as RSS."""
    feeds = load_feeds(include_disabled=True)
    for f in feeds:
        if f["name"] == feed_name:
            return fetch_feed(f)
    return fetch_rss_feed({"name": feed_name, "url": url, "type": "rss"})


def fetch_feed(feed: dict) -> int:
    """Dispatch a single feed config by type."""
    ftype = (feed.get("type") or "rss").lower()
    if ftype in ("api", "scrape"):
        return fetch_special_feed(feed)
    return fetch_rss_feed(feed)


def fetch_all(dry_run: bool = False):
    """
    Fetch all enabled feeds.
    dry_run=True: validate connectivity / parse counts without writing to DB
      (still logs to stdout; does not upsert).
    Returns (new_count, error_count).
    """
    init_db()
    feeds = load_feeds()
    new_total = 0
    errors = 0

    for feed in feeds:
        name = feed["name"]
        try:
            if dry_run:
                n = _dry_run_one(feed)
                flag = "WARN" if n == 0 else "DRY"
                print(f"[{flag}] {name}: {n} items visible")
            else:
                n = fetch_feed(feed)
                new_total += n
        except Exception as e:
            print(f"[ERR] {name}: {e}")
            errors += 1
            if not dry_run:
                conn = get_db()
                try:
                    _log_fetch(conn, name, feed.get("url", ""), "error", str(e), 0, 0)
                finally:
                    conn.close()

    return new_total, errors


def _dry_run_one(feed: dict) -> int:
    """Fetch+parse without DB writes; return item count."""
    ftype = (feed.get("type") or "rss").lower()
    if ftype in ("api", "scrape"):
        from special_sources import fetch_special
        return len(fetch_special(feed))

    items = _entries_from_rss(feed)
    return len(_prepare_items(feed, items, fetch_summaries=False))


if __name__ == "__main__":
    import sys

    init_db()
    if len(sys.argv) > 1 and sys.argv[1] == "all":
        new, errs = fetch_all()
        print(f"Done: {new} new items, {errs} errors")
    elif len(sys.argv) > 1 and sys.argv[1] == "dry-run":
        new, errs = fetch_all(dry_run=True)
        print(f"Dry-run done: {errs} errors (no DB writes)")
    elif len(sys.argv) > 1 and sys.argv[1] == "rebuild-fts":
        from db import rebuild_fts_index
        count = rebuild_fts_index()
        print(f"FTS5 index rebuilt: {count} rows indexed")
    elif len(sys.argv) > 1 and sys.argv[1] == "backfill":
        conn = get_db()
        rows = conn.execute(
            "SELECT id, published FROM items WHERE published_ts IS NULL"
        ).fetchall()
        print(f"Backfilling {len(rows)} rows...")
        updated = 0
        for row in rows:
            try:
                dt = parsedate_to_datetime(row["published"])
                conn.execute(
                    "UPDATE items SET published_ts = ? WHERE id = ?",
                    (dt.isoformat(), row["id"]),
                )
                updated += 1
            except Exception:
                pass
        conn.commit()
        conn.close()
        print(f"Updated {updated} rows")
    elif len(sys.argv) > 1 and sys.argv[1] == "list":
        for f in load_feeds(include_disabled=True):
            en = "ON " if f.get("enabled", True) is not False else "OFF"
            print(f"  [{en}] {(f.get('type') or 'rss'):7} {f['name']}  ({f.get('category','')})")
    else:
        feeds = load_feeds()
        feed = feeds[0]
        print(f"Testing: {feed['name']}")
        n = fetch_feed(feed)
        print(f"Inserted {n} new items")
