"""
Static site builder for GitHub Pages deployment.
- Fetches all RSS feeds
- Exports data as static JSON files
- Generates a self-contained index.html (no Flask, no backend)
- Designed to run in GitHub Actions cron

Usage:
    python build.py          # fetch + export + generate HTML
    python build.py --no-fetch  # skip fetching, use existing DB data
"""

import json
import os
import re
import html as html_module
from datetime import datetime, timezone
from collections import defaultdict

# Reuse existing fetcher and db modules
from fetcher import fetch_all, load_feeds
from db import init_db, get_db

# Output directory for static site
DIST_DIR = os.path.join(os.path.dirname(__file__), "docs")
DATA_DIR = os.path.join(DIST_DIR, "data")


def ensure_dirs():
    """Create output directories."""
    os.makedirs(DATA_DIR, exist_ok=True)


def fetch_data():
    """Fetch all RSS feeds into the database."""
    print("=== Fetching RSS feeds ===")
    init_db()
    new, errs = fetch_all()
    print(f"Done: {new} new items, {errs} errors")
    return new, errs


def export_items_json():
    """Export all items as a JSON file for the frontend to consume."""
    print("=== Exporting items JSON ===")
    conn = get_db()
    try:
        rows = conn.execute("""
            SELECT id, feed_name, title, link, published, published_ts, summary, zh_summary
            FROM items
            ORDER BY COALESCE(published_ts, fetched_at, '1970-01-01') DESC
        """).fetchall()
        items = [dict(r) for r in rows]
        for it in items:
            if it.get("zh_summary"):
                it["display_summary"] = it["zh_summary"]
        print(f"Exported {len(items)} items")

        # Write full data
        out_path = os.path.join(DATA_DIR, "items.json")
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False, separators=(",", ":"))
        return items
    finally:
        conn.close()


def export_meta_json(items):
    """Export metadata: feeds, categories, years, stats, and source health."""
    print("=== Exporting metadata JSON ===")
    from db import get_feed_health
    from fetcher import is_feed_stale, newest_published_ts, stale_after_days

    feeds_json = load_feeds(include_disabled=True)
    health_map = {h["feed_name"]: h for h in get_feed_health()}

    # Build category map
    cat_map = {}
    feed_lookup = {}
    for f in feeds_json:
        cat = f.get("category", "未分类")
        cat_map.setdefault(cat, []).append(f["name"])
        feed_lookup[f["name"]] = f

    # Count items and empty summaries per feed
    feed_counts = defaultdict(int)
    empty_summaries = defaultdict(int)
    feed_items = defaultdict(list)
    year_set = set()
    for item in items:
        feed_counts[item["feed_name"]] += 1
        feed_items[item["feed_name"]].append(item)
        if not (item.get("summary") or "").strip():
            empty_summaries[item["feed_name"]] += 1
        ts = item.get("published_ts") or ""
        if ts and len(ts) >= 4:
            year_set.add(ts[:4])

    # Feeds with counts and last fetch health
    feeds = []
    unhealthy = []
    for f in feeds_json:
        enabled = f.get("enabled", True) is not False
        health = health_map.get(f["name"], {})
        count = feed_counts.get(f["name"], 0)
        newest = newest_published_ts(feed_items.get(f["name"], []))
        stale_days = stale_after_days(f)
        stale = bool(enabled and count and is_feed_stale(newest, stale_days))
        status = health.get("last_status") or ("disabled" if not enabled else "unknown")
        if not enabled:
            status = "disabled"
        elif status == "ok" and count == 0:
            status = "empty"
        elif status == "ok" and stale:
            status = "stale"
        row = {
            "name": f["name"],
            "url": f["url"],
            "category": f.get("category", ""),
            "count": count,
            "enabled": enabled,
            "status": status,
            "last_error": health.get("last_error"),
            "last_fetched": health.get("last_fetched"),
            "empty_summaries": empty_summaries.get(f["name"], 0),
            "newest_published": newest,
            "stale_after_days": stale_days,
        }
        feeds.append(row)
        if enabled and status in ("error", "empty", "stale", "unknown"):
            unhealthy.append(f["name"])

    # Categories with counts. cat_map was built from every configured feed,
    # including disabled ones; counts stay based on exported items.
    categories = []
    for cat, names in cat_map.items():
        total = sum(feed_counts.get(n, 0) for n in names)
        categories.append({"name": cat, "count": total})

    # Years (sorted desc)
    years = sorted(year_set, reverse=True)

    meta = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_items": len(items),
        "feeds": feeds,
        "categories": categories,
        "years": years,
        "unhealthy_feeds": unhealthy,
        "empty_summaries": sum(empty_summaries.values()),
    }

    out_path = os.path.join(DATA_DIR, "meta.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, separators=(",", ":"))
    print(
        f"Meta: {len(feeds)} feeds, {len(categories)} categories, {len(years)} years, "
        f"{len(unhealthy)} unhealthy"
    )


def _write_digest(payload: dict):
    out_path = os.path.join(DATA_DIR, "digest.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))


def generate_and_export_digest(force: bool = False):
    """Export today's digest. Model analysis runs only when DIGEST_ENABLED is set.

    A feed build does not call DeepSeek by default. Pass --digest, or set
    DIGEST_ENABLED=true, to generate or refresh the brief. An existing digest
    for today is reused unless force is true.
    """
    print("=== Daily digest ===")
    from llm import digest_enabled, is_configured, public_llm_error

    if not digest_enabled():
        reason = "disabled" if is_configured() else "unconfigured"
        print("Digest skipped — DeepSeek analysis is optional and off for this build")
        _write_digest({
            "exists": False,
            "status": reason,
            "message": "今日简报未生成。DeepSeek 分析是可选项，默认不会在每次抓取时调用。",
        })
        return None

    try:
        from digest import generate_daily_digest
        data = generate_daily_digest(force=force)
        data["exists"] = True
        data["status"] = "ok"
        _write_digest(data)
        print(f"Digest: {data.get('hero_headline', '')[:60]}")
        print(f"Idea sparks: {len(data.get('idea_sparks') or [])}")
        return data
    except Exception as e:
        print(f"[WARN] digest generation failed: {e}")
        _write_digest({
            "exists": False,
            "status": "error",
            "message": public_llm_error(e),
        })
        return None


def generate_html():
    """Generate a self-contained static index.html in docs/.

    Uses templates/static.html directly — no regex substitution needed,
    which avoids backslash mangling in JS regex literals.
    """
    print("=== Generating static index.html ===")

    template_path = os.path.join(os.path.dirname(__file__), "templates", "static.html")
    with open(template_path, "r", encoding="utf-8") as f:
        html = f.read()

    # Copy favicon + shared stylesheet to docs/
    import shutil
    favicon_src = os.path.join(os.path.dirname(__file__), "static", "favicon.svg")
    if os.path.exists(favicon_src):
        shutil.copy(favicon_src, os.path.join(DIST_DIR, "favicon.svg"))

    css_src = os.path.join(os.path.dirname(__file__), "static", "styles", "app.css")
    if os.path.exists(css_src):
        os.makedirs(os.path.join(DIST_DIR, "styles"), exist_ok=True)
        shutil.copy(css_src, os.path.join(DIST_DIR, "styles", "app.css"))

    out_path = os.path.join(DIST_DIR, "index.html")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"Generated {out_path}")


def main():
    import sys
    no_fetch = "--no-fetch" in sys.argv
    want_digest = "--digest" in sys.argv
    force_digest = "--force-digest" in sys.argv
    if want_digest or force_digest:
        os.environ["DIGEST_ENABLED"] = "true"

    ensure_dirs()

    if not no_fetch:
        fetch_data()
    else:
        print("Skipping fetch (--no-fetch)")
        init_db()

    from db import rebuild_fts_index
    rebuild_fts_index()

    items = export_items_json()
    export_meta_json(items)
    generate_and_export_digest(force=force_digest)
    generate_html()

    print("\n=== Build complete ===")
    print(f"Output: {DIST_DIR}/")
    print(f"  index.html")
    print(f"  styles/app.css")
    print(f"  data/items.json ({len(items)} items)")
    print(f"  data/meta.json")
    print(f"  data/digest.json")
    print(f"  favicon.svg")


if __name__ == "__main__":
    main()
